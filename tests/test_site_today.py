"""Delivered jobs, private contact cards and the schema 28 upgrade."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3

import pytest

from contact_scenarios import Replay, case, person
from jobagent import applications, contact_cards, db as storage, demo, discord_bot, outreach, tracking, today
from jobagent.db import SCORE_REVISION, connect_db, initialize_db
from jobagent.pipeline import contacts, filters, notes, review_desk, reviews
from jobagent.pipeline.contact_fields import handle
from jobagent.pipeline.contact_rank import Contact, research
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.gaps import GAPS, gap_description
from jobagent.pipeline.qualifications import CRITERIA_VERSION
from jobagent.pipeline.matching import fact_excerpt
from jobagent.pipeline.normalize import Job, normalize_job
from jobagent.pipeline.professional import profile, publication
from jobagent.privacy import contact_data
from jobagent.providers.contacts import EMAIL, PROFILE, SEARCH
from jobagent.sources.common import RawPosting
from test_delivery import legacy_database
from test_reviews import add, config
from test_site import TODAY, TRACKER, client, site_script

ZONE = outreach.ZONE
NOW = datetime(2026, 12, 23, 2, tzinfo=UTC)  # Tuesday afternoon Pacific
DAY = NOW.astimezone(ZONE).date()
SITE = Path(__file__).parents[1] / "src/jobagent/site"


@pytest.fixture
def act(database):
    policy = replace(load_filter_policy(demo.seed(database, now=NOW)), notes="model")

    def request(action="list", job=1, *, now=NOW, **args):
        return today.respond(database, policy, dict(action=action, id=job, **args), now=now)
    return request


def person_args(card):
    return dict(contact=card["id"], version=card["version"])


def test_later_can_commit_during_inventory_screen(database, act, sample_data, monkeypatch):
    evaluate = filters.evaluate_job
    def save_while_screening(*args, **kwargs):
        monkeypatch.setattr(filters, "evaluate_job", evaluate)
        act("later", 1, receipt="during-screen")
        return evaluate(*args, **kwargs)

    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, timeout=.1, **kw))
    monkeypatch.setattr(filters, "evaluate_job", save_while_screening)
    assert filters.filter_database(database, load_filter_policy(sample_data.parent / "config.yaml"), now=NOW)
    assert act()["picks"][0]["decision"] == "later"


@pytest.mark.parametrize("tail,expected", [
    (["**Tools:** SQL", "Hours:** Nine", "**Travel**: None", "Team: ** Analytics", "Compute x**2. Use * for wildcards."],
     ["Tools: SQL", "Hours: Nine", "Travel: None", "Team: Analytics", "Compute x**2. Use * for wildcards."]),
    (["Job Info", "Job Identification", "38094", "Job Category", "Analytics",
      "Posting Date", "12/22/2026", "Location", "New York, NY"], []),
    (["JOB INFO", "Job Identification:", "38094", "Job Category"], []),
    (["Job ID", "AB-423", "Job Schedule", "Full time"], []),
    (["Job Info", "Job Category", "Operations", "Job Type", "Hybrid"], []),
    (["Job Info", "Job ID", "T-31", "Locations", "River Bend, OR", "Fairview, WA", "Job Shift", "Day"], []),
    (["Job Info", "Job ID", "T-31", "Locations", "River Bend, OR", "Write reports"], None),
    (["Job Info", "Job ID", "T-31", "Locations", "Write reports", "Fairview, WA"], None),
    (["Job Info", "Job ID", "T-31", "Job Category", "Analytics", "Fairview, WA"], None),
    (["Job Info", "Job ID", "T-31", "Locations", "River Bend, OR", "Training", "Fairview, WA"], None),
    (["SQL", "R", "Write tests", "Lead reviews"], None),
    (["Job Identification", "38094"], None),
    (["Job Info", "Job Category", "Design", "Write code", "Run tests"], None),
    (["Job Info", "Job ID", "38094", "Job Category", "Analytics", "Ask questions."], None),
    (["Job Info", "Job ID", "38094", "Job Category", "Design", "Benefits", "Dental", "Vision"], None),
    (["(Philadelphia, PA", "Jersey City, NJ", "Simsbury, CT)"],
     ["(Philadelphia, PA, Jersey City, NJ, Simsbury, CT)"]),
    (["Offices (St. Paul, MN", "New York, NY)", "SQL"], ["Offices (St. Paul, MN, New York, NY)", "SQL"]),
    (["(Philadelphia, PA", "Write SQL", "Simsbury, CT)"], None),
    (["(Philadelphia, PA", "Jersey City, NJ"], None),
])
def test_display_only_posting_cleanup(database, act, tail, expected):
    bullets = ["Strong SQL and Python", "Build models", "Write clearly"]
    raw = "\n".join(["Requirements", *bullets, *tail])
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text=? WHERE id=1", (raw,))
    detail = act("detail")
    assert detail["why"][-1]["line"] == bullets[0]
    site_script("", """
        const before = JSON.stringify(job);
        const sections = displaySections(job.sections);
        assert.deepEqual(sections.flatMap(s => [s.heading, ...s.lines].filter(Boolean)), expected);
        const posting = article(job).children.find(child=>child.className==="description");
        assert.deepEqual(findAll(posting, "li").slice(0,3).map(li=>li.textContent), expected.slice(1,4));
        assert.equal(JSON.stringify(job), before);
    """, job=detail, expected=["Requirements", *bullets, *(tail if expected is None else expected)])
    with connect_db(database) as db:
        assert db.execute("SELECT raw_text FROM jobs WHERE id=1").fetchone()[0] == raw


def test_locations_footer_at_end_of_about_section(database, act):
    about = "ABOUT COPPER HARVEST"
    intro = "We run neighborhood seed exchanges. " + "Each shop has a volunteer coordinator. " * 12
    footer = ["Job Info", "Job Identification", "12345", "Job Category", "Data Science",
              "Posting Date", "12/21/2026", "Job Schedule", "Full time", "Locations",
              "100 Main Street, Philadelphia, PA, 19103, US", "New York, NY, United States",
              "Simsbury, CT, United States", "Philadelphia, PA, United States", "Whitehouse Station, NJ, United States"]
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text=? WHERE id=1", ("\n".join([about, intro, *footer]),))
    section, = act("detail")["sections"]
    assert section["heading"] == about and list(section["lines"][1:]) == footer
    site_script("", """
        const displayed = displaySections([source]);
        assert.deepEqual(displayed, [{...source, lines:[source.lines[0]]}]);
        assert.equal(source.lines.at(-1), "Whitehouse Station, NJ, United States");
    """, source=section)


@pytest.mark.parametrize("heading,count", [
    ("In this role, you will", 9), ("Required", 8), ("How You'll Contribute", 14), ("Primary Duties", 7),
])
def test_bullets_follow_short_posting_lines_even_with_other_kind(heading, count):
    lines = ["Measure supply costs.", "Plan deliveries", "Test models with Python and R.",
             "Explain a forecast. Describe the largest source of uncertainty.",
             "Compare changes in inventory across regions every week.", "Write clear notes", "Review the results."]
    section = dict(kind="other", heading=heading, lines=["Your work includes:", *(lines * 2)[:count]])
    site_script("", """
        const [title, intro, list] = descriptionSection(source).children;
        assert.equal(title.tag, "h3");
        assert.equal(intro.tag, "p");
        assert.equal(intro.textContent, source.lines[0]);
        assert.equal(list.tag, "ul");
        assert.deepEqual(list.children.map(li=>li.textContent), source.lines.slice(1));
    """, source=section)


def test_paragraphs_and_lists_in_the_same_posting(act):
    site_script("", """
        const intro = job.sections.find(s=>s.heading==="About the role");
        assert.equal(intro.kind, "duty");
        const prose = [
          intro,
          {heading:"Our work", lines:["We run a bakery. Each shift starts early.",
            "You will rotate between shops. We will cover travel.", "Meet the team."]},
          {heading:"Work", lines:["A long statement ".repeat(18),"Another long statement ".repeat(15),"Visit shops"]},
          {heading:"Daily routine", lines:["Track costs","Meet vendors"]},
          {heading:"Salary range", lines:["North region","82,000 to 96,000","South region","72,000 to 84,000"]},
          {heading:"Equal employment opportunity", lines:["We consider all applicants.","We value inclusion.","Ask for assistance."]},
          {heading:"Offices", lines:["17 Mock Street","River Bend, OR 97000","Fairview, WA, United States"]}
        ];
        for (const item of prose) {
          const section=descriptionSection({...item, kind:"duty"});
          assert.deepEqual(findAll(section, "p").map(p=>p.textContent), item.lines);
          assert.equal(findAll(section, "li").length, 0);
        }
        const tasks = ["Calculate unit costs", "Improve forecasts", "Write reports"];
        const other = ["The pay range is $65,000 to $80,000.", "We are an equal opportunity employer.",
          "17 Mock Street, River Bend, OR, 97000, US"];
        const mixed = descriptionSection({heading:"Job",kind:"other",lines:[...tasks,...other]});
        assert.deepEqual(findAll(mixed,"li").map(li=>li.textContent), tasks);
        assert.deepEqual(findAll(mixed,"p").map(p=>p.textContent), other);
    """, job=act("detail"))


def test_today_selects_earlier_row_without_replacing_the_list(act):
    listing = act()
    listing["earlier"][-1].update(secondLook="2026-12-05", location="Seattle, WA")
    details = {j["id"]: act("detail", j["id"]) for j in listing["picks"] + listing["earlier"]}
    assert sum(len(line) for s in details[1]["sections"] for line in s["lines"]) > 3000
    site_script("", """
        site.request = async q => q.action === "list" ? fixture : details[q.id];
        await refresh();
        assert.equal(currentJob, 1);
        const first = nodes.picks.children[0], earlier = nodes.rows.children.at(-1);
        assert.equal(first["aria-pressed"], "true");
        assert.equal(earlier.tag, "button");
        const [place, br, label] = earlier.children[0].children.slice(-3);
        assert.equal(place.textContent, "Seattle, WA");
        assert.equal(br.tag, "br");
        assert.match(label.textContent, /^Second look/);
        assert.equal(findAll(earlier, "button").length, 1);
        nodes.lane.scrollTop = 140;
        earlier.focus();
        await earlier.onclick();
        assert.equal(currentJob, 5);
        assert.equal(nodes.rows.children.at(-1), earlier);
        assert.equal(earlier["aria-pressed"], "true");
        assert.equal(first["aria-pressed"], "false");
        assert.equal(nodes.lane.scrollTop, 140);
        assert.ok(nodes.detail.scrolled);
        assert.equal(document.activeElement, earlier);
        for (const matches of [false,true]) {
          screen.matches = matches;
          const card = textContent(pickCard({...fixture.picks[0],close:true,gap:"Long explanation"}));
          assert.match(card, /Close match/);
          assert.doesNotMatch(card, /Long explanation/);
        }
        window.scrollY = 250;
        await refresh({reopen:currentJob, idle:true});
        assert.equal(currentJob, 5);
        assert.equal(window.scrollY, 250);
        assert.equal(nodes.lane.scrollTop, 140);
    """, wide=True, fixture=listing, details=details)


@pytest.mark.parametrize("wide", [True, False])
def test_minute_refresh_with_focused_pick_and_new_delivery(act, wide):
    listing = act()
    details = {j["id"]: act("detail", j["id"]) for j in listing["picks"]}
    site_script("", """
        await settle();
        const tick = async () => { intervals.get(60000)(); await settle(); };
        const chosen = nodes.picks.children[1];
        chosen.focus();
        await chosen.onclick();
        assert.equal(currentJob, 2);
        assert.equal(site.idle(), true);
        const rail = () => document.querySelector(".rail");
        window.scrollY=360;
        nodes.lane.scrollTop=125;
        rail().scrollTop=55;
        const next = {...fixture.picks[0], id:24, title:"New planning role"};
        fixture = {...fixture, day:"2026-12-23", picks:[next],
          earlier:[fixture.picks[2], fixture.picks[0], fixture.picks[1], ...fixture.earlier]};
        await tick();
        assert.match(textContent(nodes.picks), /New planning role/);
        assert.equal(currentJob, 2);
        assert.equal(nodes.rows.children[2]["aria-pressed"], "true");
        assert.equal(document.activeElement, nodes.rows.children[2]);
        assert.deepEqual(document.activeElement.focusOptions, {preventScroll:true});
        assert.deepEqual([window.scrollY,nodes.lane.scrollTop,rail().scrollTop], [360,125,55]);
        rail().focus();
        await tick();
        assert.equal(document.activeElement, rail());
        const apply = () => findAll(rail(),"a").find(a=>a.className==="apply primary");
        apply().focus();
        await tick();
        assert.equal(document.activeElement, apply());
        const later = () => findAll(rail(),"button").find(b=>b.textContent==="Later");
        later().focus();
        await tick();
        assert.equal(document.activeElement, later());
        details[2].decision = "later";
        await tick();
        assert.equal(later(), undefined);
        assert.equal(document.activeElement, nodes.lane);
        assert.deepEqual(nodes.lane.focusOptions, {preventScroll:true});
        assert.deepEqual([window.scrollY,nodes.lane.scrollTop,rail().scrollTop], [360,125,55]);
    """, wide=wide, fixture=listing, details=details, boot="""
        get("demo").hidden = true;
        site.request = async q => q.action === "list" ? fixture : details[q.id];
    """)


def test_idle_refresh_respects_changes_during_the_request(act):
    site_script("", """
        site.request = async q => q.action === "list" ? fixture : job;
        await refresh();
        const second = job.people[1];
        await openJob(job.id, second.id);
        const edit = () => findAll(nodes.detail, "button").find(b=>b["aria-label"]==="Add email");
        edit().focus();
        await refresh({reopen:currentJob, idle:true});
        assert.equal(document.activeElement, edit());
        assert.ok(textContent(nodes.detail).includes(second.name));

        let finish;
        site.request = async q => q.action === "list" ? fixture : new Promise(resolve=>finish=resolve);
        const pending = refresh({reopen:currentJob, idle:true});
        await settle();
        const select = findAll(nodes.detail, "select")[0];
        select.focus();
        window.scrollY = 400;
        finish(job);
        await pending;
        assert.equal(document.activeElement, select);
        assert.ok(select.isConnected);
        assert.equal(window.scrollY, 400);
    """, wide=True, fixture=act(), job=act("detail"))


def test_delivered_cards_lazy_description_pay_and_evidence(database, act, monkeypatch):
    splitter = today.sections
    monkeypatch.setattr(today, "sections", lambda *a: pytest.fail("split on list"))
    listing = act()
    a, b, c = listing["picks"]
    assert listing["day"] == str(DAY) and listing["due"] == 2
    assert (a["company"], a["title"], a["location"], a["age"], a["work"], a["fit"]) == (
        "Ribbon Works", "Product data scientist", "US remote", "Posted 6 hours ago", 9, 8)
    assert [x["pay"] for x in (a, b, c)] == ["$135,000 to $160,000", "$115,000 to $130,000", "Pay not listed"]
    assert all(word not in str(listing) for word in ("sections", "pricing experiments", "Emery", "raw_text", "checks"))
    monkeypatch.setattr(today, "sections", splitter)
    detail = act("detail")
    assert detail["pay"] == a["pay"] and detail["why"][-1]["line"] == "Strong SQL and Python"
    assert "SQL and Python" in detail["why"][-1]["excerpt"] and "demo-1" not in str(detail)
    assert detail["gaps"] and "Marketplace or payments experience" not in str(detail["gaps"])
    with connect_db(database) as db:
        raw, = db.execute("SELECT raw_text FROM jobs WHERE id=1").fetchone()
        assert all(line in str(detail["sections"]).replace("\\'", "'") for line in raw.splitlines())
        db.execute("""UPDATE jobs SET salary_bands='[[141000,null,"",false]]',
                   raw_text='Requirements\nA completely different duty' WHERE id=1""")
        db.execute("UPDATE job_scores SET reason='Unverified',evidence='[\"fabricated\"]' WHERE job_id=1")
        db.execute("DELETE FROM job_scores WHERE job_id=3")
        db.execute("UPDATE contact_openings SET due=NULL")
    assert act()["picks"][0]["pay"] == "from $141,000" and act()["due"] == 1
    for job in (1, 3):
        item = act("detail", job)
        assert not item["why"] and not item["gaps"] and not item["unfinished"] and "Unverified" not in str(item)


def test_today_and_application_read_saved_pay_and_quiet_tools(database, sample_data):
    config = demo.seed(database, now=NOW)
    assert not load_filter_policy(config).quiet_tools
    policy = load_filter_policy(sample_data.parent / "config.yaml")
    assert policy.quiet_tools == {"excel", "tableau"}
    database.with_name("master_resume.yaml").write_text(json.dumps({
        "bullets": [{"id": "one", "text": "Used SQL to analyze harvests."}]}))
    text = """The salary range is between $70,000 and $120,000 per year.
Required
Proficiency in spreadsheets.
Experience with Tableau or Power BI.
Experience with Power BI.
Build and maintain data pipelines with Excel.
A CPA license and Tableau would be helpful."""
    saved = '[[70000,70000,"",false],[120000,120000,"",false]]'
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text=?,salary_bands=? WHERE id=1", (text, saved))
    listing = today.respond(database, policy, dict(action="list"), now=NOW)
    assert listing["picks"][0]["pay"] == "$70,000 to $120,000"
    for detail in (today.respond(database, policy, dict(action="detail", id=1), now=NOW),
                   tracking.respond(database, policy, dict(action="detail", ref="1"), now=NOW)):
        assert detail["pay"] == "$70,000 to $120,000"
        assert {"line": "Experience with Tableau or Power BI."} in detail["why"]
        assert [gap["note"] for gap in detail["gaps"]] == [
            "Power BI isn't on your resume.",
            "Asks for building or running pipelines. Your resume doesn't show this.",
            "Check whether this is required.",
        ]
    with connect_db(database) as db:
        assert db.execute("SELECT salary_bands FROM jobs WHERE id=1").fetchone()[0] == saved


def test_resume_excerpt_uses_database_directory_and_only_cited_facts(database):
    config = demo.seed(database)
    settings = json.loads(config.read_text())
    settings["selection"]["notes"] = "model"
    config.write_text(json.dumps(settings))
    folder = config.parent / "settings"
    folder.mkdir()
    config = config.rename(folder / "config.yaml")
    resume = database.with_name("master_resume.yaml")
    fact = "Earlier projects involved reporting. Built SQL and Python dashboards " + "for large teams " * 10
    bullets = [{"id": "cited-id", "text": fact}, {"id": "uncited-id", "text": "Ignore me."}]
    resume.write_text(json.dumps(dict(bullets=bullets)))
    line = "Strong SQL and Python"
    with connect_db(database) as db:
        assessment = dict(checks=[
            dict(requirement=line, support="meets", ids=["missing-id", "cited-id"], retrieved=["uncited-id"]),
            dict(requirement="Invented requirement", support="exceeds", ids=["uncited-id"])])
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=1", (json.dumps(assessment),))
    with client(database, config) as http:
        def why():
            result = http.post(TODAY, json=dict(action="detail", id=1)).json()
            assert not any(s in str(result) for s in ("cited-id", "missing-id", "Ignore me", "Invented requirement"))
            return result["why"]

        assert why() == [dict(line=line, excerpt=fact_excerpt(fact, line, width=95))]
        resume.write_text(json.dumps(dict(bullets=bullets[1:])))
        assert why() == [dict(line=line, excerpt=None)]
        resume.unlink()
        assert why() == [dict(line=line, excerpt=None)]
    assert ".excerpt { display: block" in (SITE / "today.css").read_text()


@pytest.mark.parametrize("endpoint, job", [(TODAY, {"id": 1}), (TRACKER, {"ref": "1"})])
def test_site_checks_resume_beside_database_for_both_pages(database, endpoint, job):
    config = demo.seed(database)
    folder = config.parent / "settings"
    folder.mkdir()
    config = config.rename(folder / "config.yaml")
    resume = database.with_name("master_resume.yaml")
    resume.write_text(json.dumps({"bullets": [{"id": "school", "text": "Bachelor of Science in Botany."}],
                                  "professional_experience_years": 2}))
    text = "Required\nMaster's degree required.\nAbility to obtain a clearance.\n4+ years of experience."
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text=? WHERE id=1", (text,))
        scores = db.execute("SELECT * FROM job_scores ORDER BY rowid").fetchall()
    with client(database, config) as http:
        def gaps():
            response = http.post(endpoint, json=dict(action="detail", **job))
            assert response.status_code == 200
            return response.json()["gaps"]

        clearance = "Needs a security clearance you'd have to obtain."
        assert [entry["note"] for entry in gaps()] == [
            "Asks for a master's degree. Your resume lists a bachelor's.", clearance,
            "Asks for 4+ years. Your resume lists 2.",
        ]
        expected = [
            {"line": "Ability to obtain a clearance.", "note": clearance},
            {"line": "Your resume file couldn't be read, so years, tools and degrees weren't compared."},
        ]
        resume.unlink()
        assert gaps() == expected
        resume.write_text("invalid profile")
        assert gaps() == expected
    with connect_db(database) as db:
        assert db.execute("SELECT * FROM job_scores ORDER BY rowid").fetchall() == scores


@pytest.mark.parametrize("category", GAPS)
def test_only_finished_warnings_use_neutral_wording(database, act, category):
    line = "Marketplace or payments experience"
    check = dict(requirement=line, gap=category, support="missing", type="required")
    assessment = json.dumps(dict(checks=[check], criteria_version=CRITERIA_VERSION))
    with connect_db(database) as db:
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=1", (assessment,))
    gap, = act("detail")["gaps"]
    assert gap["line"] == line and gap["excerpt"] is None
    assert GAPS[category].lower() in gap["note"] and "led this work" not in gap["note"]
    assert gap_description(dict(raw_text=line, assessment=assessment)) == (
        f"{GAPS[category]} not fully documented · “{line}”")


@pytest.mark.parametrize("parts", [
    dict(limits=["required tool"]), dict(limits=["duty ownership"]), dict(limits=["total tenure"]),
    dict(limits=["operating scope"]), dict(limits=["uncovered requirement"]), dict(decision="incomplete"),
    dict(decision="unresolved"), dict(matched=2, targets=5),
])
def test_limits_and_skill_counts_do_not_create_warnings(database, act, parts):
    assessment = json.dumps(dict(components=parts))
    with connect_db(database) as db:
        db.execute("UPDATE stretch_picks SET pick_date=? WHERE job_id=5", (str(DAY),))
        db.execute("UPDATE picks SET delivered_at=NULL WHERE pick_date=?", (str(DAY),))
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=5", (assessment,))
    assert not act("detail", 5)["gaps"]
    assert act()["picks"][0]["gap"] is None
    assert gap_description(dict(raw_text="Write reports.", assessment=assessment)) is None


def test_stretch_alongside_main_and_empty_discord_reason(database, act):
    with connect_db(database) as db:
        db.execute("UPDATE stretch_picks SET pick_date=? WHERE job_id=5", (str(DAY),))
    assert [j["id"] for j in act()["picks"]] == [1, 2, 3, 5]
    with connect_db(database) as db:
        db.execute("UPDATE picks SET delivered_at=NULL WHERE pick_date=?", (str(DAY),))
    close, = act()["picks"]
    assert close["close"] and close["fit"] == 6 and "statistical modeling" in close["gap"]
    assert act("detail", 5)["gaps"][0]["line"] == close["gap"]
    with pytest.raises(ValueError):
        act("detail", 1)
    act("applied", 5, receipt="close-123")
    assert act()["picks"][0]["decision"] == "applied"
    with connect_db(database) as db:
        db.execute("UPDATE stretch_picks SET delivered_at=NULL")
        db.execute("UPDATE contact_openings SET due=NULL")
        db.execute("INSERT INTO older_applications VALUES ('15')")
        db.execute("INSERT INTO runs(kind,run_date,status,counts) VALUES('post',?,'succeeded',?)",
                   (str(DAY), json.dumps(dict(shortfall="Two openings closed.", deferred_scores={"9": "fixture"}))))
    notice, _ = discord_bot._daily_notice(database, discord_bot.DiscordSettings("fixture", 1, 2), NOW)
    assert act()["empty"] == notice == ("No matches today.\nTwo openings closed.\n"
                                       "1 posting was deferred until the next nightly run.")


@pytest.mark.parametrize("fit,work,close", [(7, 7, False), (9, 6, True), (6, 8, True), (5, 9, True)])
@pytest.mark.parametrize("earlier", [False, True])
def test_close_match_shows_latest_score_gaps_and_original_date(database, act, fit, work, close, earlier):
    line = "Build demand forecasts for new stores."
    assessment = dict(criteria_version=CRITERIA_VERSION, previous=dict(fit=7, work_alignment=8),
                      checks=[dict(requirement=line, type="required", support="partial", gap="method")])
    with connect_db(database) as db:
        if not earlier:
            db.execute("UPDATE stretch_picks SET pick_date=? WHERE job_id=5", (str(DAY),))
            db.execute("UPDATE picks SET delivered_at=NULL WHERE pick_date=?", (str(DAY),))
        db.execute("UPDATE jobs SET raw_text=? WHERE id=5", (line,))
    key = "earlier" if earlier else "picks"
    before = act()[key]
    assert next(j for j in before if j["id"] == 5)["close"]
    with connect_db(database) as db:
        # Leave the old 6 in place to catch a lookup that still filters by fit.
        db.execute("""INSERT INTO job_scores(job_id,model,track,fit,work_alignment,score_revision,reason,
                      evidence,assessment,scored_at) VALUES(5,'updated','da',?,?,?,'Updated','[]',?,?)""",
                   (fit, work, SCORE_REVISION, json.dumps(assessment), NOW.isoformat()))
    after = act()[key]
    assert [(j["day"], j["id"]) for j in after] == [(j["day"], j["id"]) for j in before]
    detail = act("detail", 5)
    card = next(j for j in after if j["id"] == 5)
    assert detail["day"] == card["day"] and detail["close"] is card["close"] is close
    assert (detail["fit"], detail["work"]) == (fit, work)
    assert [warning["line"] for warning in detail["gaps"]] == [line]
    assert card["gap"] == (line if close else None)
    assert applications.rate_card(database, 5, 7, 6)
    with connect_db(database) as db:
        assert db.execute("SELECT agent_fit,agent_work FROM card_ratings WHERE job_id=5").fetchone() == (fit, work)


def test_close_match_respects_configured_fit_and_secondary_market_floor(database, act, metro_config):
    config = json.loads(metro_config.read_text())
    config["location"]["secondary_minimum_work_alignment"] = 8
    config["selection"].update(minimum_resume_fit=9, minimum_work_alignment=5)
    path = database.parent / "thresholds.yaml"
    path.write_text(json.dumps(config))
    policy = load_filter_policy(path)
    for fit, work, close in [(8, 9, True), (9, 7, True), (9, 8, False)]:
        with connect_db(database) as db:
            db.execute("UPDATE jobs SET location='Denver, CO',raw_text='Work on site in Denver.' WHERE id=5")
            db.execute("UPDATE job_scores SET fit=?,work_alignment=? WHERE job_id=5", (fit, work))
        result = today.respond(database, policy, dict(action="list"), now=NOW)
        assert next(j for j in result["earlier"] if j["id"] == 5)["close"] is close


def test_previous_fourteen_local_days_and_later(database, act):
    with connect_db(database) as db:
        db.execute("UPDATE stretch_picks SET pick_date=? WHERE job_id=5", (str(DAY - timedelta(days=14)),))
        db.execute("UPDATE picks SET pick_date=? WHERE job_id=4", (str(DAY - timedelta(days=13)),))
    assert [(j["id"], j["decision"], j["close"]) for j in act()["earlier"]] == [(4, "later", False), (5, None, True)]
    assert act("detail", 4)["sections"] and act("detail", 5)["close"]
    act("later", 5, receipt="earlier-later")
    act("later", 3, receipt="today-later")
    act("skip", 2, receipt="skip-today", reason="company")
    act("applied", 1, receipt="apply-today")
    assert [j["id"] for j in act(now=NOW + timedelta(days=1))["earlier"]] == [3, 4]
    with connect_db(database) as db:
        db.execute("UPDATE job_availability SET status='closed' WHERE job_id=4")
        db.execute("UPDATE jobs SET expires_at=? WHERE id=5", (int(NOW.timestamp()),))
    assert not act()["earlier"]
    for job in (4, 5, 6, 10, 1234, True, 2**65):
        with pytest.raises(ValueError):
            act("detail", job)


@pytest.mark.parametrize("status,destination,company", [
    ("active", "https://careers.example.org/position/42", True),
    ("active", "http://jobs.example.com/details/123", True),
    ("active", "https://hiringcafe.com/job/42", False),
    ("active", "https://himalayas.app/companies/fixture/jobs/demo", False),
    ("unverified", "https://careers.example.org/position/42", False),
    ("active", "javascript:alert(1)", False), ("active", "file:///private", False),
    ("active", "https://user@example.org/jobs/5", False), ("active", "//example.org/jobs/7", False),
])
def test_application_link_uses_only_saved_verified_destination(database, act, status, destination, company):
    with connect_db(database) as db:
        db.execute("UPDATE job_availability SET status=?,destination=? WHERE job_id=1", (status, destination))
    assert act("detail")["apply"] == dict(url=destination if company else "https://example.com/jobs/1",
                                          label="Apply on company site" if company else "Open posting")
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET url='data:text/html,unsafe' WHERE id=1")
    assert act("detail")["apply"] is None


@pytest.mark.parametrize("reason", ["closed", "expired"])
def test_closed_posting_keeps_decisions_and_contact_actions(database, act, reason):
    with connect_db(database) as db:
        if reason == "closed":
            db.execute("UPDATE job_availability SET status='closed' WHERE job_id IN (1,2,3)")
        else:
            db.execute("UPDATE jobs SET expires_at=? WHERE id IN (1,2,3)", (int(NOW.timestamp()),))
    job = act("detail")
    assert job["closed"] and job["apply"] is None and job["people"][0]["available"]
    act("applied", receipt="closed-application")
    act("edit", field="x", value="@owner_edit", **person_args(job["people"][0]))
    contact = act("detail")["people"][0]
    assert contact["x"] == "owner_edit"
    act("contacted", channel="X", receipt="closed-contact", **person_args(contact))
    assert act("detail")["people"][0]["state"] == "contacted"
    act("skip", 2, reason="other", note="Closed", receipt="closed-skip")
    assert act("detail", 2)["decision"] == "skip"
    act("add", 3, name="Example Person")
    manual, = act("detail", 3)["people"]
    act("applied", 3, receipt="applied-before-closure")
    assert outreach.application(database, "3", 0, "rejected", "rejected", NOW)
    assert act("detail", 3)["final"]
    with pytest.raises(ValueError, match="outreach"):
        act("contacted", 3, channel="email", receipt="after-final", **person_args(manual))
    with pytest.raises(ValueError, match="outreach"):
        act("add", 3, name="More People")
    script = (SITE / "today.js").read_text()
    assert "This posting is closed." in script and "if (!job.closed" not in script
    assert 'closed, apply, button("I applied"' in script


@pytest.mark.parametrize("action", ["applied", "skip"])
def test_later_remains_actionable_the_same_day(act, action):
    link = act("detail")["apply"]
    act("later", receipt="later-today")
    assert act()["picks"][0]["decision"] == "later"
    assert act("detail")["apply"] == link and link
    act(action, receipt="next-decision", reason="company")
    assert act("detail")["decision"] == action
    act("undo", receipt="next-decision")
    assert act("detail")["decision"] == "later" and not act("detail")["undo"]
    script = (SITE / "today.js").read_text()
    assert 'job.decision === "later" ? reasons' in script and "picks.filter(j => !j.decision)" in script


def test_saved_undo_survives_site_restart_and_earlier_job_leaving_list(database):
    config = demo.seed(database)
    with client(database, config) as http:
        saved = http.post(TODAY, json=dict(action="skip", id=4, reason="pay", receipt="last-skip")).json()
        assert saved["notice"] == "Skipped."
    with client(database, config) as http:
        listing = http.post(TODAY, json=dict(action="list")).json()
        assert "last-skip" not in str(listing) and listing["previous"]["id"] == 4
        assert all(j["id"] != 4 for j in listing["earlier"])
        detail = http.post(TODAY, json=dict(action="detail", id=4)).json()
        assert detail["undo"] == saved["undo"] and detail["undoOnly"]
        assert http.post(TODAY, json=dict(action="undo", id=4, receipt=detail["undo"])).is_success
        restored = http.post(TODAY, json=dict(action="detail", id=4)).json()
        assert restored["decision"] == "later" and not restored["undo"]
    assert "undoButton(job.id, job.undo)" in (SITE / "today.js").read_text()


@pytest.mark.parametrize("action", ["applied", "skip", "later"])
def test_receipts_concurrent_retry_and_undo(database, act, action):
    data = dict(receipt="same-receipt", reason="pay")
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda _: act(action, **data), range(3)))
    assert all(r["undo"] == data["receipt"] for r in results)
    assert data["receipt"] not in str(act()) and not act("detail", 2)["undo"]
    assert act("detail")["undo"] == data["receipt"]
    with connect_db(database) as db:
        assert db.execute("SELECT action,reason FROM feedback WHERE job_id=1").fetchall() == [
            (action, "pay" if action == "skip" else None)]
    board = tracking.snapshot(database, NOW, ZONE)
    assert bool(next(j for j in board["jobs"] if j["ref"] == "1")["applied"]) == (action == "applied")
    with pytest.raises(ValueError):
        act(action, 2, **data)
    with pytest.raises(ValueError):
        act("undo", 2, **data)
    for _ in range(2):
        act("undo", **data)
    assert not act(action, **data)["undo"]
    assert act("detail")["decision"] is None and not act("detail")["undo"]
    with connect_db(database) as db:
        assert not db.execute("SELECT 1 FROM feedback WHERE job_id=1").fetchall()
        assert db.execute("SELECT count(*) FROM today_decisions WHERE undone=1").fetchone() == (1,)


def test_skip_reasons_discord_and_prior_decision_survives_undo(database, act):
    assert act()["reasons"] == discord_bot.SKIP_REASONS
    for malformed in ({}, {"reason": "unknown"}, {"reason": "other", "note": " "},
                      {"reason": "other", "note": "!" * 501}):
        with pytest.raises(ValueError):
            act("skip", receipt="invalid-1", **malformed)
    with pytest.raises(ValueError):
        act("later")
    storage.save_discord_feedback(database, job_id=1, interaction_id="123", action="later")
    saved = act("skip", reason="other", note="Wrong sector", receipt="my-receipt")
    assert storage.save_discord_feedback(database, job_id=1, interaction_id="124", action="applied") == ("skip", False)
    with connect_db(database) as db:
        assert db.execute("SELECT reason,note FROM feedback WHERE job_id=1 AND action='skip'").fetchone() == (
            "other", "Wrong sector")
    act("undo", receipt=saved["undo"])
    assert act("detail")["decision"] == "later"


@pytest.mark.parametrize("change", ["stage", "messaged", "discord", "board", "another tab"])
def test_refuse_stale_undo(database, act, change):
    receipt = "guarded-decision"
    act("later" if change in ("discord", "board") else "applied", receipt=receipt)
    if change == "stage":
        assert outreach.application(database, "1", 0, "interview", "stage", NOW)
    elif change == "messaged":
        card = act("detail")["people"][0]
        act("contacted", channel="LinkedIn", receipt="contact-after-save", **person_args(card))
    elif change == "discord":
        assert storage.save_discord_feedback(database, job_id=1, interaction_id="42", action="skip", reason="pay")[1]
    elif change == "board":
        applications.log_links(database, "https://example.com/jobs/1")
    else:
        act("applied", 2, receipt="another-tab")
    assert not act("detail")["undo"] and receipt not in str(act("detail"))
    with pytest.raises(ValueError, match="undo"):
        act("undo", receipt=receipt)
    assert act("detail")["decision"] == ("skip" if change == "discord" else "applied")


def test_drawn_job_scores_and_reasons_blind_until_passed(database, config, add):
    add(1, fit=7, work=4, now=NOW)
    reviews.batch(database, config, now=NOW)
    with connect_db(database) as db:
        db.execute("INSERT INTO stretch_picks VALUES(1,?,1,NULL,?)", (str(DAY), NOW.isoformat()))
        db.execute("""UPDATE job_scores SET assessment='{"checks":[{"support":"partial","gap":"tool",
            "requirement":"Analyze weekly product usage in region 1."},
            {"support":"meets","requirement":"Analyze weekly product usage","ids":["secret-key"]}]}'""")
    (database.parent / "master_resume.yaml").write_text(json.dumps({
        "bullets": [{"id": "secret-key", "text": "Private product usage research."}]}))
    policy = replace(load_filter_policy(config), notes="model")
    for action in ("list", "detail"):
        result = today.respond(database, policy, dict(action=action, id=1), now=NOW)
        card = result["picks"][0] if action == "list" else result
        assert card["work"] is card["fit"] is card["gap"] is None
        assert not card.get("why") and not card.get("gaps") and "NEVER_DISPLAY" not in str(result)
        assert "secret-key" not in str(result) and "Private product" not in str(result)
    reviews.record(database, 1)
    card = today.respond(database, policy, dict(action="detail", id=1), now=NOW)
    assert (card["work"], card["fit"]) == (4, 7) and card["gap"]
    assert card["why"][0]["excerpt"] == "Private product usage research." and "secret-key" not in str(card)


def test_hostile_plain_text_and_copy_boundary(database, act):
    attack = '<img src=x onerror="alert(1)"> & </script>'
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET company=?,title=?,raw_text=? WHERE id=3", (attack, attack, "About us\n" + attack))
    act("add", 3, name=attack, role=attack, email="alex+jobs@example.com")
    detail = act("detail", 3)
    assert detail["people"][0]["name"] == detail["company"] == detail["title"] == attack
    assert attack in detail["sections"][0]["lines"]
    script = (SITE / "today.js").read_text()
    assert not any(x in script for x in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("))
    assert "navigator.clipboard.writeText(address)" in script and "range.selectNodeContents(span)" in script
    assert "Press Ctrl+C" in script and "noopener noreferrer" in script and 'target = "_blank"' in script
    css = (SITE / "today.css").read_text()
    assert "user-select: all" in css and "overflow-wrap: anywhere" in css


def test_saved_alternatives_only_and_contact_fields(database, act, monkeypatch):
    monkeypatch.setattr(contacts.Directory, "read", lambda *a, **k: pytest.fail("unexpected provider request"))
    primary, alternative = act("detail")["people"]
    assert primary["shared"] and primary["note"] and len(primary["email"]) > 50 and primary["x"]
    assert alternative["name"] == "Rowan Fiction" and alternative["profile"] != primary["profile"]
    assert len(act("detail", 2)["people"]) == 1 and not act("detail", 3)["people"]
    with pytest.raises(ValueError):
        act("edit", 2, field="x", value="wrong", **person_args(primary))
    act("contacted", channel="X", receipt="chosen-alternative", **person_args(alternative))
    assert act("detail")["people"][1]["state"] == "contacted"
    script = (SITE / "today.js").read_text()
    assert "Someone else" in script and "else add();" in script and "No other saved contacts" not in script
    assert "Shared background: " in script and r"match(/\p{L}/u)" in script
    assert "https://app.apollo.io/" in script and "https://x.com/search?f=user" in script
    assert "https://www.linkedin.com/search/results/people/" in script


def test_add_alongside_saved_alternatives_and_reject_duplicates(act):
    original = act("detail")["people"]
    act("add", name="Sam Example", profile="https://linkedin.com/in/sam-example/",
        email="sam@example.org", x="@sam_example")
    manual, *saved = act("detail")["people"]
    assert saved == original and manual["name"] == "Sam Example"
    for duplicate in (dict(name=" sam  EXAMPLE "), dict(name="Sam", email="SAM@example.org"),
                      dict(name="Sam", x="https://x.com/Sam_Example"),
                      dict(name="Another", profile="https://www.linkedin.com/in/SAM-example"),
                      dict(name=original[1]["name"]), dict(name="Someone", email=original[0]["email"])):
        with pytest.raises(ValueError, match="already"):
            act("add", **duplicate)
    act("add", name="Taylor Example")
    newest, older, *saved = act("detail")["people"]
    assert newest["name"] == "Taylor Example" and older == manual and saved == original


@pytest.mark.parametrize("channel", ["LinkedIn", "email", "X"])
def test_add_person_contact_and_business_day_reminder(database, act, channel, monkeypatch):
    monkeypatch.delenv("JOBAGENT_FOLLOWUP_DAYS", raising=False)
    act("add", 3, name="Morgan Sample", role="Finance lead", profile="https://linkedin.com/in/morgan-sample/",
        email="morgan+work@finance.example.org", x="https://twitter.com/morgan_sample/")
    card, = act("detail", 3)["people"]
    assert card["profile"] == "https://www.linkedin.com/in/morgan-sample"
    assert card["emailAdded"] and card["xAdded"] and card["x"] == "morgan_sample"
    act("contacted", 3, channel=channel, receipt="morgan-contacted", **person_args(card))
    with pytest.raises(ValueError):
        act("contacted", 3, channel=channel, receipt="morgan-contacted", **person_args(card))
    due = datetime(2026, 12, 29, 9, tzinfo=ZONE)
    assert act(now=due - timedelta(seconds=1))["due"] == 3
    assert act(now=due)["due"] == 3
    entry = next(c for c in tracking.snapshot(database, due, ZONE)["contacts"] if c["job_id"] == 3)
    assert entry["channel"] == channel and entry["dueNow"] and entry["due"] == due.timestamp()
    assert [e["action"] for e in entry["history"]] == ["contacted"]


def test_name_only_contact_and_no_invalid_channel(act):
    act("add", 3, name="River Example")
    card, = act("detail", 3)["people"]
    assert not any(card[key] for key in ("profile", "email", "role", "x"))
    with pytest.raises(ValueError):
        act("contacted", 3, channel="phone", receipt="not-used", **person_args(card))
    act("contacted", 3, channel="LinkedIn", receipt="a-message", **person_args(card))
    assert act("detail", 3)["people"][0]["state"] == "contacted"


@pytest.mark.parametrize("key,invalid", [
    ("name", "   "), ("role", "Lead (415) 555-0112"), ("email", "user@"), ("email", "personal @example.org"),
    ("email", "a@bad..example.com"), ("email", "a@example.com\nBcc: b@example.org"), ("x", "not a handle"),
    ("profile", "https://linkedin.com.evil.example/in/someone"), ("profile", "https://linkedin.com/company/abc"),
    ("profile", "javascript:evil()"), ("profile", "https://example.com/people/foo"),
])
def test_invalid_card_data_is_atomic(act, key, invalid):
    with pytest.raises(ValueError):
        act("add", 3, **{"name": "Sample Person", key: invalid})
    assert not act("detail", 3)["people"]
    if key in ("email", "x"):
        with pytest.raises(ValueError):
            act("edit", 1, field=key, value=invalid, **person_args(act("detail")["people"][0]))


@pytest.mark.parametrize("value,expected", [
    ("@good_1", "good_1"), ("good", "good"), ("https://www.x.com/Hi_2/", "Hi_2"),
    ("https://twitter.com/abc", "abc"), ("https://x.com/abc/status/1", ""),
    ("https://x.com/search?q=bad", ""), ("@someone-too-long", ""), ("bad.name", ""),
    ("https://x.com.evil.example/abc", ""), ("https://evil.example@x.com/abc", ""),
    ("https://x.com/home", ""), ("a"*16, ""), ("javascript:alert(1)", ""), (None, ""),
])
def test_x_handle_validation(value, expected):
    assert handle(value) == expected


@pytest.mark.parametrize("source", ["search", "profile", "email", "wrong", "missing", "conflict", "non-linkedin"])
def test_x_requires_same_profile_and_no_extra_requests(source):
    url = person()["url"]
    base = person() if source != "profile" else {"url": url}
    if source == "non-linkedin":
        base.update(url="https://example.org/people/ada", x="@ada")
    if source in ("search", "conflict"):
        base["twitter_url"] = "https://x.com/ada"
    email = {"twitterHandle": "ada" if source != "conflict" else "other"}
    if source != "missing":
        email["linkedin_url"] = url if source in ("email", "conflict") else url + "2"

    class Directory(Replay):
        def read(self, op, *args, **kwargs):
            calls.append(op)
            return {SEARCH: [base], PROFILE: person(xUrl="https://twitter.com/ada"),
                    "exa": [], EMAIL: email}[op]

    calls = []
    directory = Directory([], [])
    directory.affiliations = []  # No optional résumé-driven profile check for a complete lead.
    result = research(directory, case("x", [])[1], set())
    assert result.x == ("ada" if source in ("search", "profile", "email") else "")
    assert calls == [SEARCH, "exa"] + ([PROFILE] if source == "profile" else []) + (
        [] if source == "non-linkedin" else [EMAIL])


def test_edit_refresh_clear_and_no_provider_numbers(database, suggestions, config, monkeypatch):
    policy = load_filter_policy(config)
    stamp = datetime.now(UTC)

    def act(action, **data):
        return today.respond(database, policy, dict(action=action, id=1, **data), now=stamp)

    def first():
        return act("detail")["people"][0]

    for key, value in (("email", "saved+work@example.org"), ("x", "https://x.com/owner_value")):
        act("edit", field=key, value=value, **person_args(first()))
    assert first()["emailAdded"] and first()["xAdded"]
    number = "+1 (415) 555-0112"

    def replacement(self, op, *args, **kw):
        if op == SEARCH:
            return [person("Data Scientist, Credit Risk", phone=number, mobile=number, twitter="different",
                           education=[{"phoneNumber": number}])]
        if op == EMAIL:
            return dict(workEmail="other@juniperkite.example", verified=True, linkedinUrl=suggestions.profile,
                        phones=[number])
        return []

    monkeypatch.setattr(contacts.Directory, "read", replacement)
    for clear in (False, True):
        if clear:
            for key in ("email", "x"):
                act("edit", field=key, value="", **person_args(first()))
        with connect_db(database) as db:
            db.execute("UPDATE contact_cache SET retry_after=0")
        lead, = contacts.research(database, [1], ZONE)
        card = first()
        assert lead.email == card["email"] == ("" if clear else "saved+work@example.org")
        assert lead.x == card["x"] == ("" if clear else "owner_value")
        assert card["emailAdded"] == card["xAdded"] == (not clear)
        board = tracking.snapshot(database, stamp, ZONE)
        assert next(p for p in board["contacts"] if p["id"] == card["id"])["email"] == card["email"]
        with connect_db(database) as db:
            assert number not in str(list(db.iterdump()))
        for item in (act("list"), act("detail"), lead, board, discord_bot._contact_text(lead)):
            assert number not in str(item) and "phone" not in str(item).lower()


def test_contact_numbers_removed_without_losing_urls_or_excerpts(database, act, monkeypatch):
    number = "+1 (415) 555-0199"
    directory = contacts.Directory(database, None, lambda: NOW)
    monkeypatch.setenv("MONID_API_KEY", "example")
    raw = dict(name="Example Person", phone=4155550199, nested=[dict(cellPhone=number, note=number)],
               fax=number, title="Lead +44 20 7946 0999")
    monkeypatch.setattr(directory, "monid", lambda *a, **k: raw)
    assert directory.read(SEARCH) == dict(name="Example Person", nested=[dict(note="")], title="Lead")
    assert "555" not in str(directory._batch)
    url = "https://www.linkedin.com/in/jane-doe-1234567890"
    article = "https://example.org/blog/4746990008"
    assert profile({"url": url}) == url
    assert publication(dict(posts=[dict(title="Testing", author="Jane Doe", url=article)]),
                       "Jane Doe") == (article, "Testing")
    act("add", 3, name="Jane Doe", profile=url)
    assert act("detail", 3)["people"][0]["profile"] == url
    for scheme in ("http", "https"):
        link = scheme + "://job-boards.greenhouse.io/x/jobs/4746990008"
        clean = contact_data(dict(url=link, excerpt=f"Team lead {number} at {link}", directDial=number))
        assert clean["url"] == link and link in clean["excerpt"] and "Team lead" in clean["excerpt"]
        assert "555" not in str(clean) and "directDial" not in clean


def test_refetch_requisition_preserves_scored_pending_pick_and_original_text(database, config):
    number = "4746990008"
    title = f"Data Scientist (Req {number})"
    body = f"Responsibilities\nBuild reports for requisition {number}.\nCall (415) 555-0199."
    posting = RawPosting(title, f"https://example.org/jobs/{number}", body, ("Seattle",))
    # Seed the pre-upgrade fields independently of the normalization under test.
    key = json.dumps(["example", title.casefold(), ["seattle"]])
    saved = Job("greenhouse", "Example", title, "Seattle", posting.url, "greenhouse", None, body, key)
    assert storage.save_jobs(database, [saved]) == 1
    storage.save_job_score(database, 1, "fixture", dict(track="ds", fit=9, work_alignment=8, work_mode=None,
                           years_required=None, reason="Reports", evidence=["Build reports"], flags=[]))
    fresh = normalize_job("greenhouse", "Example", "greenhouse", posting)
    assert (fresh.title, fresh.raw_text, fresh.dedupe_key) == (title, body, key)
    other = normalize_job("demo", "Example " + number, None, replace(posting, locations=("Office " + number,)))
    assert other.company.endswith(number) and other.location.endswith(number)
    with connect_db(database) as db:
        db.execute("INSERT INTO picks VALUES(1,?,'ds',1,NULL,?,NULL)", (str(DAY), SCORE_REVISION))
        scores = db.execute("SELECT * FROM job_scores").fetchall()
        assert scores and storage.store_job(db, fresh) == (1, False)
        assert db.execute("SELECT title,raw_text,dedupe_key FROM jobs").fetchone() == (title, body, key)
        assert db.execute("SELECT * FROM job_scores").fetchall() == scores
        assert db.execute("SELECT job_id,delivered_at FROM picks").fetchall() == [(1, None)]
        db.execute("UPDATE picks SET delivered_at=?", (NOW.isoformat(),))
    policy = load_filter_policy(config)
    detail = today.respond(database, policy, dict(action="detail", id=1), now=NOW)
    assert detail["title"] == title and number in str(detail["sections"]) and "555-0199" in str(detail["sections"])
    assert tracking.snapshot(database, NOW, ZONE)["jobs"][0]["title"] == title
    today.respond(database, policy, dict(action="skip", reason="other", note=body,
                                        receipt="saved-note", id=1), now=NOW)
    with connect_db(database) as db:
        assert db.execute("SELECT note FROM feedback").fetchone() == (body,)


def test_practice_preserves_requisition_text(database, config, add):
    title, line = "Data Analyst (Req 4746990008)", "Build reports for 4746990008."
    add(1, title=title, raw="Responsibilities\n" + line, fit=7, now=NOW)
    item, = reviews.batch(database, config, now=NOW)
    posting = review_desk._posting(item)
    assert posting["title"] == title and line in posting["sections"][0]["lines"]


def test_untouched_and_reviewed_cards_expire_after_seven_days(database, act):
    lead = act("detail", 2)["people"][0]
    assert outreach.update(database, lead["id"], lead["version"], "reviewed", "reviewed", now=NOW)
    seven = NOW + timedelta(days=7)
    assert act("detail", now=seven - timedelta(seconds=1))["people"][0]["name"] == "Emery Example"
    for job in (1, 2):
        assert not act("detail", job, now=seven)["people"]
    contacts.warm(database, seven, ZONE)
    with connect_db(database) as db:
        assert not db.execute("SELECT * FROM contact_cache WHERE job_id IN (1,2)").fetchall()
        assert not db.execute("SELECT * FROM contact_openings WHERE job_id IN (1,2)").fetchall()
        assert db.execute("SELECT count(*) FROM contact_coverage WHERE job_id IN (1,2)").fetchone() == (2,)
        assert "Emery Example" not in str(list(db.iterdump()))


@pytest.mark.parametrize("condition", ["applied", "edited", "messaged", "manual"])
def test_separate_card_lifetime_and_event_counts(database, act, condition):
    job = 3 if condition == "manual" else 2
    if condition == "manual":
        act("add", job, name="Brooke Sample", email="brooke@example.com")
    lead = act("detail", job)["people"][0]
    if condition == "applied":
        act("applied", job, receipt="application-2")
    if condition == "edited":
        act("edit", job, **person_args(lead), field="email", value="custom@example.org")
    if condition == "messaged":
        act("contacted", job, channel="email", receipt="email-sent", **person_args(lead))
    future = NOW + timedelta(days=100)
    contacts.warm(database, future, ZONE)
    board = tracking.snapshot(database, future, ZONE)
    saved = next(p for p in board["contacts"] if p["id"] == lead["id"])
    assert saved["name"] == lead["name"] and saved["profile"] == lead["profile"]
    if condition in ("edited", "manual"):
        assert saved["emailAdded"] and saved["email"]
    if condition != "applied":
        assert outreach.application(database, str(job), 0, "applied", "new-application", future)
    before = tracking.snapshot(database, future, ZONE)
    version = next(j for j in before["jobs"] if j["ref"] == str(job))["version"]
    assert outreach.application(database, str(job), version, "rejected", "final-stage", future)
    end = future + timedelta(days=90)
    contacts.warm(database, end - timedelta(seconds=1), ZONE)
    assert lead["name"] in str(tracking.snapshot(database, end - timedelta(seconds=1), ZONE))
    assert lead["name"] not in str(tracking.snapshot(database, end, ZONE))
    contacts.warm(database, end, ZONE)
    after = tracking.snapshot(database, end, ZONE)
    for metric in ("Contacted", "Applications", "Replies", "Shown"):
        assert before["stats"]["totals"][metric] == after["stats"]["totals"][metric]
    with connect_db(database) as db:
        dump = str(list(db.iterdump()))
        assert lead["name"] not in dump and "custom@example.org" not in dump
        if lead["profile"]:
            assert lead["profile"] not in dump


def test_shared_person_keeps_details_until_both_jobs_expire(database, act):
    lead = act("detail", 2)["people"][0]
    act("edit", 2, **person_args(lead), field="email", value="shared@example.org")
    with connect_db(database) as db:
        original = Contact(**json.loads(db.execute("SELECT card FROM contact_openings WHERE id=?",
                                                   (lead["id"],)).fetchone()[0]))
        contact_cards.remember(db, 3, replace(original, role="Recruiting lead"), int(NOW.timestamp()))
    for job in (2, 3):
        act("applied", job, receipt=f"application-{job}")
    assert outreach.application(database, "2", 0, "accepted", "first-final", NOW)
    day90 = NOW + timedelta(days=90)
    contacts.warm(database, day90, ZONE)
    board = tracking.snapshot(database, day90, ZONE)
    other = next(p for p in board["contacts"] if p["job_id"] == 3)
    assert other["name"] == lead["name"] and other["email"] == "shared@example.org"
    assert outreach.application(database, "3", 0, "withdrawn", "last-final", day90)
    contacts.warm(database, day90 + timedelta(days=90), ZONE)
    with connect_db(database) as db:
        dump = str(list(db.iterdump()))
        assert all(v not in dump for v in (lead["name"], lead["profile"], "shared@example.org"))


def test_no_draft_actions_or_controls_but_old_feedback_readable(database, config, suggestions):
    with connect_db(database) as db:
        link = outreach.link_for(db, 1, suggestions.profile)
        db.execute("INSERT INTO contact_feedback(link,value,stamp,receipt) VALUES(?,'poor draft',1,'old')", (link["id"],))
    with client(database, config) as http:
        for endpoint in (TRACKER, TODAY):
            assert http.post(endpoint, json=dict(action="draft", ref="1", id=link["id"])).status_code == 400
        board = http.post(TRACKER, json=dict(action="list")).json()
        assert any("poor draft" in r["feedback"] for r in board["contacts"])
        assert "draft" not in str(board["feedback"])
        for route in ("/", "/applied", "/today.js", "/tracking.js"):
            assert "draft" not in http.get(route).text.lower()

    async def check():
        panel = discord_bot.ContactReceipt(database, discord_bot.DiscordSettings("fixture", 1, 2), 1, suggestions)
        labels = {c.label for c in panel.children if hasattr(c, "label")}
        assert labels == {"Mark contacted", "Alternative"}
        assert all("draft" not in o.value for o in panel.menu.options)
    asyncio.run(check())


@pytest.mark.parametrize("version", [24, 26, 27])
def test_schema_28_preserves_history_and_rolls_back_all_changes(database, postings, version, monkeypatch):
    legacy_database(database, postings, version)
    url = "https://www.linkedin.com/in/jane-doe-1234567890"
    evidence = "https://job-boards.greenhouse.io/x/jobs/4746990008"
    number = "(415) 555-0199"
    with connect_db(database) as db:
        db.execute("DROP TABLE today_decisions")
        if version != 24:
            for table, columns in (("contact_people", ("owner_email", "owner_x")),
                                   ("contact_openings", ("slot", "edited", "card"))):
                for column in columns:
                    db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            db.execute("INSERT INTO contact_feedback(link,value,stamp,receipt) VALUES(1,'useful draft',1,'old')")
            db.execute("UPDATE contact_people SET profile=? WHERE id=1", (url,))
        if version == 27:
            storage._upgrade_delivery(db)
            db.execute("UPDATE picks SET delivered_at=? WHERE job_id=1", (NOW.isoformat(),))
        record = dict(name="Lee Example", role="Team lead", profile=url, note="Saved.", mobilePhone=number,
                      evidence=[dict(url=evidence, excerpt="Team lead " + number, phone=number)])
        db.execute("UPDATE contact_cache SET profile=?,result=? WHERE job_id=1", (url, json.dumps(record)))
        db.execute("INSERT INTO card_ratings(job_id,work,fit,rated_at) VALUES(1,4,7,'yesterday')")
    history = applications.history(database)
    with connect_db(database) as db:
        before = list(db.iterdump())
    migrate = contact_cards.upgrade

    def fail(db):
        migrate(db)
        assert "Lee Example" in db.execute("SELECT card FROM contact_openings WHERE job_id=1").fetchone()[0]
        raise sqlite3.OperationalError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(contact_cards, "upgrade", fail)
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            initialize_db(database)
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (version,)
        assert list(db.iterdump()) == before
    initialize_db(database)
    initialize_db(database)
    assert applications.history(database) == history and storage.card_job(database, 333) == 3
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (31,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT count(*) FROM today_decisions").fetchone() == (0,)
        assert db.execute("SELECT work,fit FROM card_ratings").fetchone() == (4, 7)
        assert db.execute("SELECT action FROM feedback ORDER BY id").fetchall() == [("applied",), ("skip",)]
        assert db.execute("SELECT action,stamp FROM contact_events").fetchall() == [("contacted", 120)]
        assert db.execute("SELECT profile FROM contact_people").fetchall() == [(url,)]
        for raw, in db.execute("SELECT card FROM contact_openings UNION ALL SELECT result FROM contact_cache"):
            saved = json.loads(raw)
            assert saved["name"] == "Lee Example" and saved["profile"] == url
            assert saved["evidence"] == [dict(url=evidence, excerpt="Team lead")]
            assert number not in raw and "phone" not in raw.lower()
        if version != 24:
            assert db.execute("SELECT value FROM contact_feedback").fetchone() == ("useful draft",)
            assert db.execute("SELECT state FROM application_events").fetchone() == ("interview",)
        if version == 27:
            assert db.execute("SELECT delivered_at FROM picks WHERE job_id=1").fetchone() == (NOW.isoformat(),)


def _replace_checks(database, checks, *, job=1, version=CRITERIA_VERSION, **extra):
    body = "\n".join(["Responsibilities", *[c["requirement"] for c in checks]])
    raw = json.dumps(dict(criteria_version=version, checks=checks, **extra))
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text=? WHERE id=?", (body, job))
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=?", (raw, job))
    return dict(raw_text=body, assessment=raw)


def test_saved_model_tool_notes_before_refresh_and_after_applying(database, sample_data):
    demo.seed(database, now=NOW)
    policy = replace(load_filter_policy(sample_data.parent / "config.yaml"), notes="model")
    checks = [
        dict(requirement="Tableau or Power BI.", support="missing", gap="tool",
             note="Not on your resume: Tableau or Power BI."),
        dict(requirement="Excel and Power BI.", support="missing", gap="tool", note="Power BI isn't on your resume."),
    ]
    _replace_checks(database, checks, notes_version=3)
    detail = today.respond(database, policy, dict(action="detail", id=1), now=NOW)
    today.respond(database, policy, dict(action="applied", id=1, receipt="applied-quiet"), now=NOW)
    tracked = tracking.respond(database, policy, dict(action="detail", ref="1"), now=NOW)
    for job in (detail, tracked):
        assert not job["why"]
        assert [gap["note"] for gap in job["gaps"]] == ["Power BI isn't on your resume."]


def test_required_warnings_first_brief_and_only_cited(database, act):
    first = "Evaluate demand forecasts for neighborhood stores"
    long = first + ", including " + "individual scenarios for every product and every region " * 4
    checks = [
        dict(requirement="Prepare a quarterly summary.", type="duty", support="partial", gap="scope"),
        dict(requirement="Analyze sales trends.", type="duty", support="missing", gap="other"),
        dict(requirement=long, type="required", support="partial", gap="method",
             ids=["unknown", "demo-3", "demo-2"], retrieved=["demo-1"]),
        dict(requirement="Hold a current food safety license.", type="required", support="missing", gap="credential"),
        dict(requirement="Prepare a quarterly summary.", type="duty", support="partial", gap="scope"),
        dict(requirement="Collect weather records.", support="missing"),
        dict(requirement="Research customer needs.", support="partial"),
        dict(requirement="Measure customer retention.", support="meets", ids=["demo-1"]),
    ]
    row = _replace_checks(database, checks)
    result = act("detail")
    assert [item["line"] for item in result["gaps"]] == [first + "…", checks[3]["requirement"], checks[0]["requirement"]]
    partial, missing, _ = result["gaps"]
    assert "Partial" in partial["note"] and "Evaluated demand forecasts" in partial["excerpt"]
    assert "No clear evidence" in missing["note"] and missing["excerpt"] is None
    assert "retention" in result["why"][0]["excerpt"] and "demo-" not in str(result)
    public = gap_description(row)
    assert first in public and "Evaluated demand" not in public
    assert "including" not in public and "demo-" not in public
    with connect_db(database) as db:
        assert db.execute("SELECT assessment FROM job_scores WHERE job_id=1").fetchone()[0] == row["assessment"]


@pytest.mark.parametrize("count", [1, 5])
def test_unverified_only_is_a_closed_disclosure_on_today_and_tracking(database, act, count):
    checks = [dict(requirement=f"Evaluate demand forecasts for store {i}.", support="unverified", gap="method",
                   type="required", ids=["demo-2"] if i else [], retrieved=["demo-1"]) for i in range(count)]
    for job in (1, 7):
        row = _replace_checks(database, checks, job=job, work_reason=checks[0]["requirement"],
                              components={"limits": ["required method"]})
        assert gap_description(row) is None
    result = act("detail")
    tracked = tracking.respond(database, replace(load_filter_policy(database.parent / "config.yaml"), notes="model"),
                               dict(action="detail", ref="7"), now=NOW)
    assert not tracked["gaps"] and not tracked["why"] and tracked["unfinished"] == result["unfinished"]
    assert not result["why"] and not result["gaps"]
    assert [r["line"] for r in result["unfinished"]] == [c["requirement"] for c in checks]
    assert result["unfinished"][0]["excerpt"] is None
    assert "demo-" not in str(result)
    label = "1 requirement wasn't fully checked" if count == 1 else "5 requirements weren't fully checked"
    site_script("", """
        const body = article(job);
        assert.ok(!body.children.some(e => e.className==="why"));
        const panels = findAll(body, "details").filter(e => e.className==="unfinished");
        assert.equal(panels.length, 1);
        const panel = panels[0];
        assert.ok(!panel.open);
        assert.equal(panel.children[0].textContent, label);
        assert.equal(findAll(panel, "li").length, job.unfinished.length);
        assert.doesNotMatch(panel.textContent, /retention|Worth checking|demo-/);
        if (job.unfinished.length>1) assert.match(panel.textContent, /Closest on your resume: +Evaluated demand/);
        const empty = article({...job,unfinished:[]});
        assert.ok(!empty.children.some(e => ["why","unfinished"].includes(e.className)));
    """, job=result, label=label)


def test_demo_demonstrates_each_kind_of_evidence(act):
    site_script("", """
        const body = article(job);
        const reasons = body.children.find(child=>child.className==="why");
        assert.deepEqual(findAll(reasons,"h3").map(h=>h.textContent), ["What matches","Worth checking"]);
        assert.match(reasons.textContent, /Evaluate demand forecasts in Python. *Your resume: +Evaluated demand/);
        assert.match(reasons.textContent, /Not clear from your resume: statistical modeling of delivery delays/);
        assert.doesNotMatch(reasons.textContent, /Closest on your resume/);
        assert.match(pickCard(job).textContent, /Stretch/);
        const pending = body.children.find(child=>child.className==="unfinished");
        assert.equal(pending.tag, "details");
        assert.ok(!pending.open);
        assert.ok(!reasons.textContent.includes(job.unfinished[0].line));
    """, job=act("detail", 5))


@pytest.mark.parametrize("line", [
    "Proficiency with Git version control and code review.", "GitHub", "Version control (Git)",
    "Must be proficient with Git.", "Participate in others’ code reviews.",
    "Participate in peer code reviews.", "Taking part in code reviews.",
    "Basic proficiency in Microsoft Office (Excel, Word, PowerPoint).", "MS Office Suite",
    "Excel basics", "Knowledge of Word and PowerPoint.", "Experience with Google Workspace.",
    "Familiarity with Jira and Slack", "Git, GitHub, Jira, Slack", "Code review participation",
])
def test_everyday_tools_never_warn_or_count_as_unfinished(line, tmp_path):
    from jobagent.pipeline.matching import Requirements
    assert not Requirements.extract("Required\n" + line).required
    for support in ("partial", "missing", "unverified"):
        check = dict(requirement=line, gap="tool", support=support)
        row = dict(raw_text=line, assessment=json.dumps(dict(checks=[check], components={"limits": ["required tool"]})))
        assert today._reasons(row, tmp_path / "missing") == ([], [], [])
        assert gap_description(row) is None


@pytest.mark.parametrize("line", [
    "Use Git and Python for simulation.", "Proficiency in SQL, Jira and Slack.",
    "Experience with Google Workspace and data modeling.", "Advanced Excel macros and PowerPoint.",
    "Lead code reviews for the analytics team.", "Participate in code reviews and build statistical models.",
    "Implement a GitHub Actions deployment workflow.", "Maintain data pipelines using Git.",
    "Git, SQL", "Jira and Python", "Excel and SQL",
])
def test_substantive_skills_survive_alongside_tools(line, tmp_path):
    from jobagent.pipeline.matching import Requirements
    assert line in Requirements.extract("Required\n" + line).required
    for support in ("partial", "unverified"):
        check = dict(requirement=line, gap="method", support=support)
        row = dict(raw_text=line, assessment=json.dumps(dict(checks=[check])))
        _, warnings, pending = today._reasons(row, tmp_path / "missing")
        assert bool(warnings) == bool(gap_description(row)) == (support == "partial")
        assert bool(pending) == (support == "unverified")


@pytest.mark.parametrize("line", [
    "Apply software engineering practices that include code review.",
    "Use Python and participate in code reviews.", "Maintain the pipeline of qualified leads.",
    "Own acquisition pipeline reporting.", "Rely on a Data Engineer to operate production pipelines.",
    "Help maintain ETL pipelines under a mentor's guidance.",
])
def test_retired_limit_hidden_before_recheck_but_real_gap_kept(database, act, line):
    obsolete = dict(requirement=line, gap="ownership", support="missing", type="required")
    actual = dict(requirement="Own renewal metrics.", gap="ownership", support="partial", type="duty")
    row = _replace_checks(database, [obsolete], version=6, components={"limits": ["ownership"]})
    assert not act("detail")["gaps"] and gap_description(row) is None
    row = _replace_checks(database, [obsolete, actual], version=6)
    warning, = act("detail")["gaps"]
    assert warning["line"] == actual["requirement"] and warning["line"] in gap_description(row)


def test_demo_pending_notes_and_scorer_keep_the_description(act):
    job = act("detail", 3)
    assert job["notesPending"] and job["sections"] and job["scorer"] == "Nemotron"
    site_script("", """
        const body = article(job);
        assert.match(body.textContent, /Scored by Nemotron/);
        assert.match(body.textContent, /Notes aren't ready yet\\./);
        assert.ok(!body.children.find(child => child.className === "why"));
        assert.ok(body.textContent.includes(job.sections[0].lines[0]));
        const old = article({...job,scorer:"Qwen",notesPending:false});
        assert.match(old.textContent, /Scored by Qwen/);
        assert.ok(!old.textContent.includes("Notes aren't ready yet."));
    """, job=job)


def test_default_rules_hide_saved_model_notes_and_decode_legacy_labels(database):
    policy = load_filter_policy(demo.seed(database, now=NOW))
    assert policy.notes == "rules"
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET company='Orchard &amp; Co.', title='Analyst &#38; Planner' WHERE id=1")
        text = "Required\nKnowledge of Tableau.\nExperience writing SQL queries.\n5. Ability to model harvests."
        db.execute("UPDATE jobs SET raw_text=? WHERE id=1", (text,))
        assessment = json.dumps(dict(checks=[
            dict(requirement="Knowledge of Tableau.", support="meets", ids=["demo-3"]),
            dict(requirement="Ability to model harvests.", support="missing", gap="other",
                 note="Not clear from your resume.")], notes_version=2))
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=1", (assessment,))
    detail = today.respond(database, policy, dict(action="detail", id=1), now=NOW)
    board = tracking.respond(database, policy, dict(action="list"), now=NOW)
    listing = today.respond(database, policy, dict(action="list"), now=NOW)
    for item in (detail, listing["picks"][0], next(row for row in board["jobs"] if row["ref"] == "1")):
        assert item["company"] == "Orchard & Co." and item["title"] == "Analyst & Planner"
    assert detail["rules"] and not detail["notesPending"] and not detail["unfinished"]
    assert all(set(item) == {"line"} and item["line"] in text for item in detail["why"])
    assert detail["gaps"] == [{"line": "Knowledge of Tableau.", "note": "Tableau isn't on your resume."}]
    assert "Not clear" not in str(detail) and "demo-3" not in str(detail)
    site_script("", """
        const body = article(job);
        const panel = body.children.find(e => e.className==="why");
        assert.deepEqual(findAll(panel, "h3").map(h=>h.textContent), ["Main requirements","Check first"]);
        assert.doesNotMatch(body.textContent, /Your resume:|Notes aren't ready|What matches|Worth checking/);
    """, job=detail)


UNCONFIRMED = "We couldn't confirm this is still open"
RECRUITER = "Posted by a recruiter. Ask who the employer is before you apply."


@pytest.mark.parametrize("mode", ["rules", "model"])
def test_posting_notes_precede_three_requirement_checks(database, sample_data, mode):
    demo.seed(database, now=NOW)
    policy = replace(load_filter_policy(sample_data.parent / "config.yaml"), notes=mode)
    quote = "Our client is looking for a data analyst."
    lines = ["Experience with Power BI.", "Knowledge of Snowflake.", "Proficiency in Looker."]
    text = "\n".join([f"Join the team. {quote} Read on.", "Requirements", *lines])
    checks = [dict(requirement=line, type="required", support="missing", gap="tool") for line in lines]
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text=? WHERE id=1", (text,))
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=1", (json.dumps(dict(match=.85, checks=checks)),))
        db.execute("""UPDATE job_availability SET status='unverified',reason='HTTP 429',
                      destination='https://www.linkedin.com/jobs/view/42' WHERE job_id=1""")

    detail = today.respond(database, policy, dict(action="detail", id=1), now=NOW)
    assert detail["apply"] == dict(url="https://example.com/jobs/1", label="Open posting")
    assert detail["gaps"][:2] == [dict(line=UNCONFIRMED), dict(line=RECRUITER, note=f"“{quote}”")]
    assert sorted(item["line"] for item in detail["gaps"][2:]) == sorted(lines)
    site_script("", """
        const panel = article(job).children.find(e => e.className === "why");
        const gap = panel.children.find(e => e.className === "gap");
        assert.equal(findAll(gap, "h3")[0].textContent, "Check first");
        assert.deepEqual(findAll(gap, "li").map(e => e.textContent.trim().replace(/ +/g, " ")),
            job.gaps.map(g => [g.line, g.note].filter(Boolean).join(" ")));
    """, job=detail)
    with connect_db(database) as db:
        db.execute("UPDATE job_availability SET status='active' WHERE job_id=1")
    confirmed = today.respond(database, policy, dict(action="detail", id=1), now=NOW)
    assert confirmed["gaps"] == detail["gaps"][1:]


@pytest.mark.parametrize("sentence", [
    "Our client is hiring an analyst.",
    "We are searching on behalf of our client.",
    "We're partnering with a software company to find an analyst.",
    "We’re partnering with an engineering firm.",
    "We are hiring for our client.",
    "We're recruiting for a client.",
    "We're partnered with an established technology company building software for retailers.",
    "We are partnered with a fast-growing regional logistics business.",
    "Our client, a Fortune 100 retailer, needs a Senior Pricing Analyst for its stores.",
    "Our client, a national broadcast organization, is seeking a data analyst.",
    "Our client, an independent publisher, seeks a marketing analyst.",
    "Our client, a small startup, is hiring a team lead.",
    "Our client, a local firm, is looking for a statistician.",
    "Example Search is partnering with our client to hire a Senior Data Scientist.",
    "We are recruiting for a Lead Data Analyst on behalf of an enterprise healthcare company.",
    "We're working with a large financial services firm, seeking an Analyst to join their team.",
    "We're working with a regional business, seeking a Pricing Lead to join the team.",
    "My client is looking for a data analyst.",
    "My client needs a senior data scientist.",
])
def test_recruiter_quotes_just_the_sentence(sentence):
    text = f"Overview\nThis is a remote job. {sentence} Apply today."
    assert notes.posting_notes("Example", text, False) == [dict(line=RECRUITER, note=f"“{sentence}”")]


@pytest.mark.parametrize("company", [
    "Example Staffing", "Example Recruitment", "Example Recruiting, LLC", "Example IT Resourcing",
])
def test_agency_name_alone_has_no_quote(company):
    assert notes.posting_notes(company, "We hire analysts.", False) == [dict(line=RECRUITER)]


@pytest.mark.parametrize("description", [
    "a specialist AI recruitment and staffing agency in New York",
    "an executive search firm", "a recruiting company", "a specialist recruitment consultancy",
])
def test_agency_description_must_be_about_the_posting_company(description):
    sentence = f"People Example is {description}."
    assert notes.posting_notes("People Example", sentence, False) == [dict(line=RECRUITER, note=f"“{sentence}”")]
    assert not notes.posting_notes("Example", sentence, False)
    assert not notes.posting_notes("People Example", f"Our partner {sentence}", False)


def test_recruiter_prefers_one_client_quote_over_agency_description_and_name():
    agency = "Example Staffing is a recruitment agency."
    client = "My client, a local publisher, is hiring an analyst."
    text = f"{agency} {client} We are recruiting for our client."
    assert notes.posting_notes("Example Staffing", text, True) == [
        dict(line=UNCONFIRMED), dict(line=RECRUITER, note=f"“{client}”"),
    ]


@pytest.mark.parametrize("text", [
    "Deliver results for our clients.", "Contact your recruiting partner.", "Agencies are not our client.",
    "Our talent acquisition team will reach out.", "We don't accept unsolicited resumes from staffing agencies.",
    "Analyze operations on behalf of our clients.", "Our client is not a staffing agency.",
    "We're partnering with our sales team.", "Work with a software company.",
    "Our client, a well-known brand, is building an internal system.",
    "My client is a software company.", "We work with a large bank.",
    "We're working with a large financial services firm. Seeking an Analyst to join our team.",
    "We're working with a large financial services firm, seeking better rates.",
    "We're working with a large financial services firm, seeking a better way to manage expenses.",
    "My client needs help with their data.", "My client is looking for a better system.",
    "You'll join as the recruiting partner for our finance teams.", "We are hiring for a Data Scientist.",
    "If contacted by a recruiting agency, please tell us.",
    "Beware of recruiting agencies who identify themselves as working on behalf of Example.",
    "We partner with a diverse range of organizations.", "Agents acting on behalf of users.",
    "Example Talent Acquisition Team is a client of a staffing agency.",
])
def test_in_house_and_agency_mentions_are_not_recruiter_posts(text):
    assert not notes.posting_notes("Example Talent Acquisition Team", text, False)


def test_recruiter_does_not_scan_across_a_long_description():
    text = "Our client, " + "a " * 10000 + ", is hiring an analyst."
    assert not notes.posting_notes("Example", text, False)


def test_unconfirmed_later_days_follow_last_check_and_decision(database, sample_data):
    demo.seed(database, now=NOW)
    policy = load_filter_policy(sample_data.parent / "config.yaml")
    later = NOW + timedelta(days=6)
    day = policy.pick_date(later)
    with connect_db(database) as db:
        db.execute("UPDATE job_scores SET assessment=json_set(assessment,'$.match',0.9) WHERE job_id IN (1,2,3,5)")
        db.execute("UPDATE job_availability SET status='unverified',reason='HTTP 403' WHERE job_id IN (1,2,3,5)")
        db.execute("UPDATE job_availability SET reason='Himalayas posting changed' WHERE job_id=2")

    def earlier():
        listing = today.respond(database, policy, dict(action="list"), now=later)
        ids = [job["id"] for job in listing["earlier"]]
        with connect_db(database) as db:
            assert [j.id for j, _ in storage.visible_jobs(db, day, later, unscored=False, policy=policy)] == ids
        return ids

    assert earlier() == [1, 3, 4]
    job = today.respond(database, policy, dict(action="detail", id=1), now=later)
    assert job["gaps"][0] == dict(line=UNCONFIRMED)
    site_script("", """
        listing = {day};
        assert.match(earlierRow(job).textContent, /Opening unconfirmed/);
        assert.doesNotMatch(earlierRow(job).textContent, /still open/);
    """, job=job, day=day)
    today.respond(database, policy, dict(action="skip", id=3, reason="company", receipt="skip-unconfirmed"), now=later)
    assert earlier() == [1, 4]
    with connect_db(database) as db:
        db.execute("UPDATE job_availability SET status='closed' WHERE job_id=1")
    assert earlier() == [4]


@pytest.mark.parametrize("topic,heading", [
    ("investor relations", "Investor Relations (25%)"),
    ("mergers and acquisitions", "M&A – 40% of your time"),
    ("mergers and acquisitions", "M&A - 25%"),
    ("mergers and acquisitions", "30% - Mergers and Acquisitions"),
    ("mergers and acquisitions", "Mergers & Acquisitions:"),
    ("investor relations", "Investor Relations:"),
])
def test_deal_heading_share_or_two_duties(topic, heading):
    text = "Key Responsibilities\n" + heading
    if "%" not in heading:
        text += "\n- Prepare board updates.\n- Build financial models."
    assert notes.posting_notes("Rain Loom", text, False) == [
        dict(line=f"A large part of this job is {topic}.", note=f"“{heading}”")]


@pytest.mark.parametrize("topic,term", [("investor relations", "investor relations"),
                                         ("mergers and acquisitions", "M&A")])
def test_three_separate_deal_duties_give_one_quote(topic, term):
    first = f"Prepare {term} materials."
    text = f"Responsibilities: {first} Review {term} budgets. Support {term} projects.\nInvestor Relations (60%)"
    assert notes.posting_notes("Rain Loom", text, False) == [
        dict(line=f"A large part of this job is {topic}.", note=f"“{first}”")]


@pytest.mark.parametrize("text", [
    "Partner with investor relations once a quarter. Build models. Review forecasts.",
    "Work with investor relations as needed\nBuild models. Review forecasts.",
    "Investor Relations (24%)\nPrepare reports.",
    "M&A:\nBuild financial models.\nBudget Planning:\nPrepare reports.",
    "Responsibilities\nPrepare M&A reports. Review M&A budgets. Support investor relations.",
    "Support M&A and M&A reviews, including M&A analysis.",
    "Support investor relations.\nSupport investor relations.\nSupport investor relations.",
    "About us\nInvestor Relations (50%)\nBuild models. Prepare reports.\nResponsibilities\nTrack sales.",
    "Company Description\nM&A\nBuild models. Prepare reports.",
    "Benefits\nM&A (50%)\nBuild models. Prepare reports.",
    "Preferred Qualifications:\nInvestor Relations (50%)\nBuild models. Prepare reports.",
    "Responsibilities\nLead customer acquisition. Manage talent acquisition. Own user acquisition.",
    "Analyze M&A deals that raise sales by 30%.",
])
def test_minor_or_unrelated_deal_mentions_are_quiet(text):
    assert not notes.posting_notes("Rain Loom", text, False)


@pytest.mark.parametrize("mode", ["rules", "model"])
def test_deal_notice_leaves_all_three_requirements(database, sample_data, mode):
    demo.seed(database, now=NOW)
    policy = replace(load_filter_policy(sample_data.parent / "config.yaml"), notes=mode)
    lines = ["Experience with Power BI.", "Knowledge of Snowflake.", "Proficiency in Looker."]
    checks = [dict(requirement=line, type="required", support="missing", gap="tool") for line in lines]
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text=? WHERE id=1", ("\n".join(["M&A (25%)", "Requirements", *lines]),))
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=1", (json.dumps(dict(match=.85, checks=checks)),))
    detail = today.respond(database, policy, dict(action="detail", id=1), now=NOW)
    assert detail["gaps"][0] == dict(line="A large part of this job is mergers and acquisitions.", note="“M&A (25%)”")
    assert sorted(g["line"] for g in detail["gaps"][1:]) == sorted(lines)
