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
from jobagent.pipeline import contacts, review_desk, reviews
from jobagent.pipeline.contact_fields import handle
from jobagent.pipeline.contact_rank import Contact, research
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.gaps import GAPS, gap_description
from jobagent.pipeline.matching import fact_excerpt
from jobagent.pipeline.normalize import Job, normalize_job
from jobagent.pipeline.professional import profile, publication
from jobagent.privacy import contact_data
from jobagent.providers.contacts import EMAIL, PROFILE, SEARCH
from jobagent.sources.common import RawPosting
from test_delivery import legacy_database
from test_reviews import add, config
from test_site import TODAY, TRACKER, client

ZONE = outreach.ZONE
NOW = datetime(2026, 12, 23, 2, tzinfo=UTC)  # Tuesday afternoon Pacific
DAY = NOW.astimezone(ZONE).date()
SITE = Path(__file__).parents[1] / "src/jobagent/site"


@pytest.fixture
def act(database):
    policy = load_filter_policy(demo.seed(database, now=NOW))

    def request(action="list", job=1, *, now=NOW, **args):
        return today.respond(database, policy, dict(action=action, id=job, **args), now=now)
    return request


def person_args(card):
    return dict(contact=card["id"], version=card["version"])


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
    assert "Marketplace or payments experience" in detail["gaps"][0]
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
        assert not item["why"] and not item["gaps"] and "Unverified" not in str(item)


def test_resume_excerpt_uses_config_directory_and_only_cited_facts(database):
    config = demo.seed(database)
    folder = config.parent / "settings"
    folder.mkdir()
    config = config.rename(folder / "config.yaml")
    resume = folder / "master_resume.yaml"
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
    script = (SITE / "today.js").read_text()
    assert '"excerpt muted small", "Your resume: " + item.excerpt' in script
    assert ".excerpt { display: block" in (SITE / "today.css").read_text()


@pytest.mark.parametrize("category,phrase", [
    ("tenure", "years"), ("tool", "this tool"), ("scope", "work of similar scope"),
    ("ownership", "led this work"), ("method", "this method"), ("credential", "qualification"),
    ("other", "experience with this work"),
])
def test_gap_wording_is_local_to_today(database, act, category, phrase):
    line = "Marketplace or payments experience"
    check = dict(requirement=line, gap=category, support="missing", type="required")
    assessment = json.dumps(dict(checks=[check], criteria_version=6))
    with connect_db(database) as db:
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=1", (assessment,))
    gap, = act("detail")["gaps"]
    assert gap.startswith(f"Asks for “{line}”. Your resume ") and phrase in gap and gap.endswith(".")
    assert gap_description(dict(raw_text=line, assessment=assessment)) == (
        f"{GAPS[category]} not fully documented · “{line}”")


@pytest.mark.parametrize("parts,phrase", [
    (dict(limits=["required tool"]), "this tool"), (dict(limits=["duty ownership"]), "led this work"),
    (dict(limits=["total tenure"]), "years"), (dict(limits=["operating scope"]), "similar scope"),
    (dict(limits=["uncovered requirement"]), "experience with this work"),
    (dict(decision="incomplete"), "couldn't be checked"), (dict(decision="unresolved"), "uncertain"),
    (dict(matched=2, targets=5), "2 of 5 skill groups"),
])
def test_gap_fallbacks_on_close_card_and_detail(database, act, parts, phrase):
    with connect_db(database) as db:
        db.execute("UPDATE stretch_picks SET pick_date=? WHERE job_id=5", (str(DAY),))
        db.execute("UPDATE picks SET delivered_at=NULL WHERE pick_date=?", (str(DAY),))
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=5", (json.dumps(dict(components=parts)),))
    gap, = act("detail", 5)["gaps"]
    assert act()["picks"][0]["gap"] == gap
    assert phrase in gap and gap.count(".") == 2 and "·" not in gap


def test_close_matches_only_when_no_main_and_empty_discord_reason(database, act):
    with connect_db(database) as db:
        db.execute("UPDATE stretch_picks SET pick_date=? WHERE job_id=5", (str(DAY),))
    assert [j["id"] for j in act()["picks"]] == [1, 2, 3]
    with connect_db(database) as db:
        db.execute("UPDATE picks SET delivered_at=NULL WHERE pick_date=?", (str(DAY),))
    close, = act()["picks"]
    assert close["close"] and close["fit"] == 7 and "statistical modeling" in close["gap"]
    assert act("detail", 5)["gaps"][0] == close["gap"]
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
    policy = load_filter_policy(config)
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
        assert db.execute("PRAGMA user_version").fetchone() == (29,)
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
