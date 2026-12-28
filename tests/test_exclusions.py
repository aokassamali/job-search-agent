"""Private employer rules tested only with fictional companies and postings."""
from datetime import timedelta
from itertools import product
import json
import re
from types import SimpleNamespace
from unicodedata import combining, normalize
from unittest.mock import Mock

import pytest

from jobagent import today, tracking
from jobagent.db import connect_db, save_job_score, save_jobs
from jobagent.pipeline import contacts, exclusions, fetch, filters, reviews, selection
from jobagent.pipeline.coverage import show_coverage
from jobagent.pipeline.discovery import import_cached
from jobagent.pipeline.fetch import boards_for_night, ingest_boards
from jobagent.pipeline.filters import filter_database, load_filter_policy
from jobagent.pipeline.selection import delivery_picks, save_delivery, select_daily
from jobagent.pipeline.triage import scoring_queue
from jobagent.scheduler import Pipeline, read_stages
from jobagent.sources.boards import Board
from jobagent.sources.pilot_feeds import freehire_record
from test_discovery_fallback import DAY, NOW, ZONE, add_local, agent, free_row, save_cached, score_for, tick


RULES = {"groups": [
    {"name": "Widgets", "names": ["example widgets", "The Acorn Workshop, Inc."],
     "contains": ["widget works"], "except": ["widget credit union"],
     "phrases": ["widget factory", ["WDG", "Department of Widgets"]], "decisive": ["WX/QZ"]},
    {"name": "Gadgets", "names": ["Widget Credit Union", "Fablehinge"], "contains": ["gadget depot"],
     "phrases": ["gadget assembly"]},
]}


def install(db, content=RULES):
    path = db.with_name("excluded_employers.json")
    path.write_text(json.dumps(content))
    return path


@pytest.fixture
def rules(database):
    install(database)
    return exclusions.load(database)


@pytest.fixture
def config(sample_data):
    return sample_data.parent / "config.yaml"


@pytest.mark.parametrize("company,blocked", [
    ("Example Widgets", True), ("The EXAMPLE-WIDGETS, LLC.", True),
    ("The Example Widgets Co., Ltd", True), ("Example &amp; Widgets", True), ("Acorn Workshop", True),
    ("Example Widgets Corp", True), ("Example Widgets Corporation", True),
    ("Example Widgets Company", True), ("Example Widgets LP", True), ("Example Widgets plc", True),
    ("Fablehinge", True), ("Fablehinge Example Health", False), ("Example Widgets Group", False),
    ("Red Widget Works North", True), ("The Widget-Works Co.", True),
    ("Redwidget Works", False), ("Widget Workshop", False), ("Gadget Depot Northwest", True),
    ("The Widget Credit Union, Inc.", False), ("", False), (None, False),
])
def test_employer_names(rules, company, blocked):
    assert rules.check(company).excluded == blocked


@pytest.mark.parametrize("body,blocked,mention", [
    ("Review WX/QZ results.", True, ""),
    ("Review wx/qz and WX/QZZ.", False, ""),
    ("Wdg, WDGs, XWDG and prewidget factory.", False, ""),
    ("Report for the Widget Factory.", False, "Widget Factory"),
    ("WDG work at a widget factory.", True, ""),
    ("Plan WDG work. The Department of Widgets is hiring.", False, "WDG"),
    ("WDG work. Department of Widgets. Another WDG project.", True, ""),
    ("Join WDG. Then report to WDG.", False, "WDG"),
    ("Widget factory, widget factory, WIDGET FACTORY.", True, ""),
    ("Gadget assembly near a widget factory.", False, "widget factory"),
    ("Equal employment opportunity for all WX/QZ applicants.", False, ""),
    ("Veterans with WX/QZ are encouraged to apply.", False, ""),
    ("We welcome military spouses with WX/QZ.", False, ""),
    ("WX/QZ decisions are independent of military status.", False, ""),
    ("Discrimination is prohibited at WX/QZ.", False, ""),
    ("WX/QZ candidates complete drug tests.", False, ""),
    ("Our WX/QZ workplace is smoke-free.", False, ""),
    ("WX/QZ is a tobacco-free workplace.", False, ""),
    ("Health insurance surcharges apply to WX/QZ staff.", False, ""),
    ("Benefits include WX/QZ access. Work with WDG.", False, "WDG"),
    ("Benefits include library access. Lead WX/QZ testing.", True, ""),
])
def test_posting_text(rules, body, blocked, mention):
    assert rules.check(None, "", body) == exclusions.Match(blocked, mention)
    assert rules.check("Juniper Staffing", "", body) == exclusions.Match(blocked, mention)
    assert rules.check("Widget Credit Union", "", body) == exclusions.Match()


def test_exclusion_patterns_skip_unrelated_sentences(rules, monkeypatch):
    patterns = [(group, decisive, keys, Mock(wraps=pattern))
                for group, decisive, keys, pattern in rules.patterns]
    monkeypatch.setattr(rules, "patterns", patterns)
    body = "Review factory schedules. " + "Analyze product metrics. " * 80 + "Manage assembly work."
    assert rules.check("Orchard", "Analyst", body) == exclusions.Match()
    assert sum(pattern.search.call_count for *_, pattern in patterns) <= 2


def test_generated_matches_and_reminder_text_agree_with_original_screen(database):
    groups = [
        dict(RULES["groups"][0], phrases=[["WDG", "widget factory"], "factory", "kit", "c++", "a.b"]),
        dict(RULES["groups"][1], phrases=["widget", "factory floor", "kit maker", "ſun"]),
    ]
    install(database, {"groups": groups})
    rules = exclusions.load(database)
    # Reference implementation before the speedup, including the old literal prefilter.
    patterns = []
    for index, group in enumerate(groups):
        for field in ("decisive", "phrases"):
            for phrase in group.get(field, []):
                aliases = phrase if isinstance(phrase, list) else [phrase]
                keys = [max(a.lower().split(), key=len) for a in aliases]
                alternatives = []
                for alias in aliases:
                    literal = r"\s+".join(map(re.escape, alias.split()))
                    alternatives.append(literal if alias != alias.lower() else f"(?i:{literal})")
                pattern = re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)")
                patterns.append((index, field, keys, pattern))

    def words(value):
        folded = normalize("NFKD", value.casefold())
        plain = "".join(char for char in folded if not combining(char))
        return " ".join(re.findall(r"[^\W_]+", plain))

    names = {exclusions._name(words(n)) for g in groups for n in g["names"]}
    exceptions = {exclusions._name(words(n)) for g in groups for n in g.get("except", [])}
    contains = [f" {words(n)} " for g in groups for n in g["contains"]]

    def original(company, title, text):
        full = words(exclusions.display_label(company))
        name = exclusions._name(full)
        if name in exceptions:
            return exclusions.Match()
        if name in names or any(part in f" {full} " for part in contains):
            return exclusions.Match(True)
        body = title + "\n" + text
        lower, hits, first = body.lower(), {}, ""
        for sentence in exclusions._SENTENCE.split(body):
            if exclusions._SKIP.search(sentence):
                continue
            for group, field, keys, pattern in patterns:
                if not any(k in lower for k in keys) or not (m := pattern.search(sentence)):
                    continue
                first = first or m[0]
                previous, count = hits.get(group, (pattern, 0))
                count += len(pattern.findall(sentence))
                if field == "decisive" or previous != pattern or count >= 3:
                    return exclusions.Match(True)
                hits[group] = pattern, count
        return exclusions.Match(mention=first)

    phrases = ["Widget\tFACTORY", "factory floor", "WDG", "wdg", "kit", "KİT", "kıt", "kit maker",
               "C++", "A.B", "WX/QZ", "wx/qz", "widget-factory", "ſun", "SUN"]
    for phrase, other, (left, right) in product(phrases, phrases, [
        ("", ""), ("(", "),"), ("_", ""), ("x", ""), ("", "2"), ("é", "!"), ("Benefits ", "."),
    ]):
        body = f"{left}{phrase}{right} {other}. {other}"
        for company, title in [("Orchard", ""), ("Orchard", phrase), ("Éxample Widgets LLC", ""),
                               ("Widget-Works Inc", ""), ("Widget Credit Union", "")]:
            assert rules.check(company, title, body) == original(company, title, body), (company, title, body)


def test_screen_reuses_exclusion_checks_until_file_changes(agent, rules, monkeypatch):
    pipe, _ = agent
    add_local(pipe, "Cedar", scored=True)
    calls = []
    blocks = []
    monkeypatch.setattr(selection, "selection_block", lambda *args: blocks.append(args))
    check = exclusions.Exclusions.check
    def count(self, *args):
        calls.append(args)
        return check(self, *args)
    monkeypatch.setattr(exclusions.Exclusions, "check", count)
    with filters.filter_session():
        for _ in range(2):
            assert pipe.vacancies(NOW)[1] == 1
        assert len(calls) == len(blocks) == 1
        install(pipe.db, {"groups": [dict(RULES["groups"][0], names=["Cedar"])]})
        assert pipe.vacancies(NOW)[1] == 0
        install(pipe.db)
        assert pipe.vacancies(NOW)[1] == 1
        assert len(calls) == 3 and len(blocks) == 2


def test_missing_and_updated_file(database):
    assert not exclusions.load(database).check("Example Widgets").excluded
    path = install(database)
    rules = exclusions.load(database)
    assert rules.check("Orchard Reports", "WX/QZ Analyst").excluded
    assert rules is exclusions.load(database)
    path.unlink()
    assert not exclusions.load(database).check("Example Widgets").excluded


@pytest.mark.parametrize("bad", [
    "{", "[]", "{}", '{"groups": "Widgets"}', '{"groups":[{"name":"Widgets"}]}',
    *[json.dumps({"groups": [{**RULES["groups"][0], key: value}]}) for key, value in (
        ("names", "Example Widgets"), ("contains", [""]), ("except", None), ("decisive", [1]),
        ("phrases", [[]]), ("phrases", [["WDG", None]]), ("name", "  "), ("excepts", []),
    )],
])
def test_invalid_private_file_stops_run_without_printing_rules(database, config, bad):
    install(database).write_text(bad)
    with pytest.raises(ValueError, match="excluded_employers.json") as caught:
        Pipeline(database, config, [], database.parent / "fictional.yaml")
    assert "Widgets" not in str(caught.value)
    with pytest.raises(ValueError, match="excluded_employers.json"):
        select_daily(database, config, set(), now=NOW)


def test_filter_queue_and_new_practice_draw(database, config, rules):
    jobs = [freehire_record(free_row(name, description=text, apply_url=f"https://jobs.example.org/{name.replace(' ', '-')}")).job for name, text in (
        ("Example Widgets", "Analyze sales."), ("Juniper Staffing", "Analyze WX/QZ orders."),
        ("Cedar Orchard", "Report WDG volumes."),
    )]
    save_jobs(database, jobs)
    policy = load_filter_policy(config)
    assert [d.reason for d in filter_database(database, policy, now=NOW)] == [
        "excluded_employer", "excluded_employer", "eligible"]
    assert [d.job.id for group in scoring_queue(database, policy, NOW).values() for d in group] == [3]
    assert [item.job_id for item in reviews.batch(database, config, now=NOW)] == [3]


def test_saved_score_pending_pick_and_stretch_cannot_override_file(database, config, monkeypatch):
    pipe = SimpleNamespace(db=database)
    add_local(pipe, "Example Widgets", scored=True)
    add_local(pipe, "Juniper Staffing", scored=True)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text='Compare WDG results across a widget factory.' WHERE id=2")
        db.execute("UPDATE job_scores SET fit=6, assessment=? WHERE job_id=2",
                   (json.dumps({"distributions": {"fit": [0]*6 + [1, 0, 0, 0]}}),))
    pick, = select_daily(database, config, set(), now=NOW).picks
    assert pick.company == "Example Widgets"
    install(database)
    monkeypatch.setattr("jobagent.pipeline.availability.cached_check", lambda *a: pytest.fail("checked excluded job"))
    selection, _ = delivery_picks(database, config, now=NOW, live_at=NOW)
    assert not selection.picks and not selection.stretches
    with connect_db(database) as db:
        assert db.execute("SELECT count(*) FROM job_scores").fetchone() == (2,)
        assert not db.execute("SELECT * FROM picks").fetchall()


def test_weak_mention_and_later_exclusion_keep_applied_history(database, config, monkeypatch):
    save_jobs(database, [freehire_record(free_row("Juniper", description="Analyze WDG requests.")).job])
    save_job_score(database, 1, "fixture", score_for("Juniper"))
    install(database)
    policy = load_filter_policy(config)
    save_delivery(database, select_daily(database, config, set(), now=NOW), NOW)
    detail = today.respond(database, policy, dict(action="detail", id=1), now=NOW)
    assert detail["gaps"] == [
        {"line": "Couldn't confirm this on the company's site."},
        {"line": "Your resume file couldn't be read, so years, tools and degrees weren't compared."},
        {"line": "This posting mentions WDG. Check whether the work is in an industry you exclude."},
    ]
    assert "Widgets" not in json.dumps(detail)
    today.respond(database, policy, dict(action="applied", id=1, receipt="a"*32), now=NOW)
    before = tracking.respond(database, policy, dict(action="detail", ref="1"), now=NOW)
    install(database, {"groups": [dict(RULES["groups"][0], names=["Juniper"])]})
    select_daily(database, config, set(), now=NOW)
    after = tracking.respond(database, policy, dict(action="detail", ref="1"), now=NOW)
    assert before["history"] == after["history"] and after["history"][0]["state"] == "applied"
    assert after["work"] == after["fit"] == 8 and not after["method"]
    monkeypatch.setattr(contacts, "configured", lambda: True)
    monkeypatch.setattr(contacts, "_research", lambda *a: pytest.fail("spent a contact lookup"))
    monkeypatch.setattr(contacts.availability, "cached_check", lambda *a: pytest.fail("spent a link check"))
    assert not contacts.research(database, [1], ZONE, clock=lambda: NOW + timedelta(hours=1))[0].profile


def test_clearance_and_unreadable_resume_fit_within_three_notes(database, config, rules):
    save_jobs(database, [freehire_record(free_row("Juniper", description="Analyze WDG requests.")).job])
    save_job_score(database, 1, "fixture", score_for("Juniper"))
    save_delivery(database, select_daily(database, config, set(), now=NOW), NOW)
    with connect_db(database) as db:
        db.execute("""UPDATE jobs SET location='Remote, Atlanta, GA',
                      raw_text='Analyze WDG requests. This job may require a security clearance.' WHERE id=1""")
    detail = today.respond(database, load_filter_policy(config), dict(action="detail", id=1), now=NOW)
    notice, *requirements = detail["gaps"]
    assert notice == {"line": "Couldn't confirm this on the company's site."}
    assert len(requirements) == 3
    assert requirements[0]["note"] == "Check whether a clearance is required."
    assert requirements[1]["line"] == "Your resume file couldn't be read, so years, tools and degrees weren't compared."
    assert "Listed as remote in Atlanta" in requirements[2]["line"]


def test_board_rotation_and_direct_fetch_skip_excluded(database, rules, monkeypatch):
    blocked = Board("The Example Widgets Company", "lever", "example")
    allowed = Board("Juniper", "lever", "juniper")
    assert boards_for_night(database, [blocked, allowed], 1, DAY) == [allowed]
    monkeypatch.setitem(fetch._FETCHERS, "lever", lambda *a: pytest.fail("requested excluded board"))
    assert ingest_boards(database, [blocked], None) == []


def test_nightly_and_coverage_count_local_and_cached_exclusions_once(agent, capsys):
    pipe, events = agent
    install(pipe.db)
    add_local(pipe, "Example Widgets", scored=True)
    for name in ("Cedar", "Juniper", "Willow"):
        add_local(pipe, name, scored=False)
    save_cached(pipe, free_row("Maple", description="Analyze WX/QZ orders."))
    assert import_cached(pipe.db, pipe.config, NOW) == 0
    assert tick(pipe)
    assert events == ["score Cedar", "score Juniper", "score Willow", "primary"]
    stages = read_stages(pipe.db, DAY)
    summary = stages["health"].counts["summary"]
    assert "Employer exclusions 2" in summary
    show_coverage(pipe.db, pipe.config)
    report = capsys.readouterr().out
    assert "Employer exclusions (excluded_employer) · 2" in report
    assert all(value not in summary + report for value in ("Widgets", "Maple", "WX/QZ"))
