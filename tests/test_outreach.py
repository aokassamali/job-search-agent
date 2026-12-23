from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
import sqlite3

import httpx
import pytest

from jobagent import applications, outreach, tracking
from jobagent.db import SCHEMA_VERSION, connect_db, initialize_db
from jobagent.pipeline import availability, contacts
from jobagent.pipeline.filters import FilterPolicy

REAL_READ = contacts.Directory.read
ZONE = outreach.ZONE
NOW = datetime(2026, 3, 6, 18, tzinfo=UTC)
URL = "https://example.org/job/77"


def board(db, action="list", now=None, **data):
    return tracking.respond(db, FilterPolicy(30, (), timezone=ZONE), dict(action=action, **data), now=now)


def first(db, profile):
    with connect_db(db) as connection:
        return outreach.link_for(connection, 1, profile)


def send(db, profile, stamp=NOW):
    link = first(db, profile)
    assert outreach.update(db, link["id"], link["version"], "contacted",
                           "first-"+profile[-3:], channel="LinkedIn", now=stamp)
    return first(db, profile)


def test_restart_retries_business_days_snooze_and_reply(database, suggestions):
    link = send(database, suggestions.profile)
    due = datetime.fromtimestamp(link["due"], ZONE)
    assert (due.day, due.hour, due.weekday()) == (13, 9, 4)  # DST crossed.
    assert not outreach.inbox(database, due-timedelta(hours=10))
    for _ in range(3):
        initialize_db(database)
        assert len(outreach.inbox(database, due)) == 1
        assert board(database, now=due)["stats"]["totals"]["Follow-ups due"] == 1
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda n: outreach.update(database, link["id"], link["version"],
                            "snooze", f"retry-{n}", now=due, reminder=True), range(3)))
    assert sum(results) == 1 and not outreach.inbox(database, due)
    later = due + timedelta(days=4)
    pending, = outreach.inbox(database, later)
    assert outreach.update(database, pending["id"], pending["version"], "replied", "reply", now=later)
    assert not outreach.inbox(database, later)
    assert not outreach.update(database, pending["id"], pending["version"], "follow-up sent",
                               "stale-attempt", now=later, reminder=True)
    assert board(database, now=later)["stats"]["totals"]["Replies"] == 1
    assert not applications.history(database)


@pytest.mark.parametrize("action", ["replied", "declined", "closed", "follow-up sent", "dismiss reminder",
                                    "dismiss", "positive reply", "conversation scheduled", "referred"])
def test_no_reminder_after_interaction(database, suggestions, action):
    link = send(database, suggestions.profile)
    assert outreach.update(database, link["id"], link["version"], action, "done", now=NOW+timedelta(days=1))
    assert not outreach.inbox(database, NOW+timedelta(days=8))
    stats = board(database)["stats"]["totals"]
    assert stats["Screens"] == stats["Interviews"] == stats["Applications"] == 0
    assert stats["Contacted"] == 1


@pytest.mark.parametrize("condition", ["closed", "withdrawn", "rejected"])
def test_closed_role_or_terminal_application_no_contact_or_new_labels(database, suggestions, condition, monkeypatch):
    send(database, suggestions.profile)
    applications.log_links(database, URL, now=NOW)
    if condition == "closed":
        with connect_db(database) as db:
            db.execute("UPDATE job_availability SET status='closed'")
    else:
        assert outreach.application(database, "1", 0, condition, "receipt-a", datetime.now(UTC))
    assert bool(outreach.inbox(database, NOW + timedelta(days=8))) == (condition == "closed")
    monkeypatch.setattr(contacts.Directory, "read", lambda *a, **k: pytest.fail("provider call"))
    assert not contacts.manual(database, 1, ZONE).profile
    assert not contacts.research(database, [1], ZONE)[0].profile
    with connect_db(database) as db:
        assert db.execute("SELECT action FROM feedback").fetchall() == [("applied",)]
        assert db.execute("SELECT count(*) FROM card_ratings").fetchone()[0] == 0
        assert not db.execute("SELECT * FROM contact_feedback").fetchall()


def test_multiple_contacts_conversion_and_unique_counts(database, suggestions):
    lead, alt = suggestions.choices()
    send(database, lead.profile)
    applications.log_links(database, URL)
    second = send(database, alt.profile)
    assert outreach.update(database, second["id"], second["version"], "replied", "reply", now=NOW+timedelta(hours=3))
    second = first(database, alt.profile)
    assert outreach.update(database, second["id"], second["version"], "referred", "referral", now=NOW+timedelta(days=3))
    version = board(database)["jobs"][0]["version"]
    for step in ("recruiter screen", "interview", "offer"):
        result = board(database, "stage", ref="1", version=version, value=step, receipt="record-"+step.split()[0])
        version = result["jobs"][0]["version"]
    stats = result["stats"]
    totals = stats["totals"]
    assert totals["Shown"] == totals["Applications"] == totals["Interviews"] == totals["Offers"] == 1
    assert totals["Replies"] == totals["Positive replies"] == totals["Referrals"] == 1
    assert totals["Contacted"] == 2 and totals["Response hours, median"] == 3
    assert any(r["label"] == "LinkedIn" and r["count"] == 1 and r["total"] == 2 for r in stats["rates"])
    assert len(result["jobs"][0]["history"]) == 4
    assert board(database, "stage", ref="1", version=0, value="rejected",
                 receipt="record-rejected")["jobs"][0]["state"] == "offer"


def test_external_link_dedup_late_resolution_preserves_events(database, monkeypatch):
    raw = URL+"?utm_test=a\n"+URL
    saved = board(database, "log", urls=raw)
    assert len(saved["jobs"]) == 1 and not saved["contacts"]
    assert len(board(database, "log", urls=raw)["jobs"]) == 1
    external = saved["jobs"][0]
    board(database, "stage", ref=external["ref"], version=external["version"], value="recruiter screen", receipt="receipt-1")
    assert external["tier"] == "external" and not external["method"]
    now = datetime.now(UTC)
    with connect_db(database) as db:
        db.execute("""INSERT INTO jobs(id,source,company,title,raw_text,url,dedupe_key,posted_at)
                    VALUES(1,'lever','Fictional Workshop','Data Scientist','Practice only',?,'test',?)""",
                   (URL, (now-timedelta(hours=8)).isoformat()))
        assert applications.index_link(db, 1, URL)
    resolved, = board(database)["jobs"]
    assert resolved["method"] == "manual" and resolved["state"] == "recruiter screen"
    assert resolved["company"] == "Fictional Workshop" and len(applications.history(database)) == 1
    monkeypatch.setenv("EXA_API_KEY", "fixture")
    monkeypatch.setenv("MONID_API_KEY", "fixture")
    calls = []

    def fake(self, op, *args):
        calls.append(op)
        if op == "catalog":
            return {"results": []}
        pytest.fail("unexpected network")

    monkeypatch.setattr(contacts.Directory, "_request", fake)
    monkeypatch.setattr(availability, "probe", lambda url, *a: availability.Availability("active", "fixture", url))
    result = board(database, "research", ref="1")
    assert calls == ["catalog"] and "manual search disabled" in result["notice"]
    board(database, "research", ref="1")
    assert calls == ["catalog"]
    with connect_db(database) as db:
        assert not db.execute("SELECT * FROM picks").fetchall()
        assert not db.execute("SELECT * FROM card_ratings").fetchall()


def test_outage_and_exhausted_budget(database, suggestions, monkeypatch):
    with connect_db(database) as db:
        db.execute("DELETE FROM contact_cache")
    # Restore just this provider boundary, preserving the suite's offline network guard.
    monkeypatch.setattr(contacts.Directory, "read", REAL_READ)
    for name in ("MONID_API_KEY", "EXA_API_KEY"):
        monkeypatch.setenv(name, "fixture")
    monkeypatch.setenv("JOBAGENT_CONTACT_EXA", "0")
    monkeypatch.setenv("JOBAGENT_CONTACT_CATALOG", "0")
    with httpx.Client(transport=httpx.MockTransport(lambda r: pytest.fail("budget"))) as client:
        result, = contacts.research(database, [1], ZONE, client=client)
        assert "daily limit" in result.issues and not result.profile
    for key in ("EXA", "CATALOG"):
        monkeypatch.delenv("JOBAGENT_CONTACT_"+key)
    with connect_db(database) as db:
        db.execute("UPDATE contact_cache SET retry_after=0")
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503, text="PRIVATE"))) as client:
        result, = contacts.research(database, [1], ZONE, client=client)
        assert result.issues.count("503") == 2 and "PRIVATE" not in result.issues


def test_version_24_history_and_atomic_failure(database, suggestions, monkeypatch):
    applications.log_links(database, URL)
    with connect_db(database) as db:
        db.execute("UPDATE contact_cache SET contacted_at=123")
        for table in ("contact_coverage", "application_events", "contact_events", "contact_feedback", "contact_openings", "contact_people"):
            db.execute("DROP TABLE "+table)
        db.execute("PRAGMA user_version=24")
    real_upgrade = outreach.upgrade

    def fail(db):
        real_upgrade(db)
        raise sqlite3.OperationalError("simulated interruption")

    with monkeypatch.context() as m:
        m.setattr(outreach, "upgrade", fail)
        with pytest.raises(sqlite3.OperationalError):
            initialize_db(database)
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (24,)
        assert not db.execute("SELECT name FROM sqlite_schema WHERE name='contact_people'").fetchone()
    initialize_db(database)
    initialize_db(database)
    assert first(database, suggestions.profile)["state"] == "contacted"
    with connect_db(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT action FROM feedback").fetchall() == [("applied",)]
        assert db.execute("SELECT stamp FROM contact_events").fetchall() == [(123,)]
    assert len(applications.history(database)) == 1 and not outreach.inbox(database)


def test_reuse_alternative_and_keep_aggregate_after_expiry(database, suggestions, monkeypatch):
    monkeypatch.setattr(contacts.Directory, "read", lambda *a, **kw: pytest.fail("no extra calls"))
    assert outreach.record(database, 1, suggestions.profile, "incorrect alumni")
    alternative, = contacts.research(database, [1], ZONE)
    assert alternative.name == "Bob Example" and not alternative.alternatives
    applications.log_links(database, URL)
    with connect_db(database) as db:
        db.execute("UPDATE contact_cache SET checked_at=1")
        db.execute("UPDATE contact_openings SET suggested=1")
    contacts.warm(database, datetime(2026, 12, 9, tzinfo=UTC), ZONE)  # No new picks that day.
    with connect_db(database) as db:
        assert not db.execute("SELECT * FROM contact_cache").fetchall()
        assert db.execute("SELECT count(*) FROM contact_people").fetchone() == (2,)
    report = board(database)
    assert report["jobs"][0]["suggested"]
    assert "Bob Example" in str(report)  # Applied jobs retain the promoted suggestion.


def test_overlapping_affiliations_same_person_two_openings(database, suggestions):
    profile = suggestions.profile
    send(database, profile)
    with connect_db(database) as db:
        db.execute("""INSERT INTO jobs(id,source,company,title,raw_text,url,dedupe_key)
                   VALUES(2,'lever','Juniper Kite','Analyst','Practice','https://example.org/job/2','two')""")
        link = outreach.suggest(db, 2, profile, "relevant team member",
                                ["Bain & Company", "UC Berkeley", "Other Firm"], int(NOW.timestamp()))
        assert profile in outreach.excluded(db, 2)
        assert db.execute("SELECT count(*) FROM contact_openings WHERE person=?", (link["person"],)).fetchone() == (2,)
        # A legacy import can associate a second actual action with the same person.
        outreach.transition(db, link, "contacted", NOW)
    assert len(outreach.inbox(database, NOW+timedelta(days=8))) == 1
    report = board(database)["stats"]
    assert report["totals"]["Contacted"] == 1
    categories = {x["label"] for x in report["rates"] if x["section"] == "Affiliation"}
    assert {"Bain & Company", "UC Berkeley", "other employer"} <= categories


def test_private_discord_inbox_restart_and_owner_controls(database, suggestions):
    import asyncio
    from types import SimpleNamespace
    from jobagent.discord_bot import PickActions
    from test_discord_bot import FakeInteraction, SETTINGS, _click

    send(database, suggestions.profile)

    async def click():
        for _ in range(2):
            interaction = FakeInteraction(41, SimpleNamespace(id=111))
            await _click(PickActions(database, SETTINGS), "History", interaction)
            assert interaction.deferred and "Follow-ups due · 1" in interaction.reply
            assert not await interaction.view.interaction_check(FakeInteraction(42, None, user_id=777))
        interaction.view.menu._values = ["replied"]
        await interaction.view.handle(FakeInteraction(43, None))
        assert not outreach.inbox(database)
    asyncio.run(click())


def test_disable_followups_and_correction_retries(database, suggestions, monkeypatch):
    monkeypatch.setenv("JOBAGENT_FOLLOWUP_DAYS", "0")
    assert send(database, suggestions.profile)["due"] is None
    assert not outreach.inbox(database)


def test_changed_posting_invalidates_cache_without_extra_exa(database, suggestions, monkeypatch):
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text='Team: Marketing Attribution'")
    assert not any(p["available"] for p in board(database)["contacts"])
    monkeypatch.setattr(contacts.Directory, "read", REAL_READ)
    monkeypatch.setenv("EXA_API_KEY", "fictional")
    seen = []

    def empty(request):
        seen.append(request.url.host)
        return httpx.Response(200, json={"results": []})

    with httpx.Client(transport=httpx.MockTransport(empty)) as client:
        lead, = contacts.research(database, [1], ZONE, client=client)
        assert not lead.profile and seen == ["api.monid.ai"]


def test_real_private_views_and_alternative_receipt(database, suggestions):
    import asyncio
    from types import SimpleNamespace
    from jobagent.discord_bot import PickActions
    from test_discord_bot import FakeInteraction, SETTINGS, _click

    with connect_db(database) as db:
        db.execute("UPDATE picks SET discord_message_id='111' WHERE job_id=1")

    async def run():
        card = SimpleNamespace(id=111)
        entry = PickActions(database, SETTINGS)
        assert entry.is_persistent()
        private = FakeInteraction(1, card)
        await _click(entry, "Contact", private)
        assert "Ada Example" in private.reply and "unconfirmed" in private.reply
        assert not await private.view.interaction_check(FakeInteraction(2, card, channel_id=900))
        labels = {getattr(child, "label", None) for child in private.view.children}
        assert not labels.intersection({"Email draft", "Connection", "LinkedIn DM"})
        assert "wrong person" in {option.value for option in private.view.menu.options}
        alt = FakeInteraction(4, card)
        await _click(private.view, "Alternative", alt)
        assert "Bob Example" in alt.reply and "specialist recruiter" in alt.reply.lower()
        await _click(alt.view, "Mark contacted", FakeInteraction(5, card))
        assert not contacts.mark_contacted(database, 1, alt.view.profile)
        assert not contacts.research(database, [1], SETTINGS.zone)[0].alternatives
        applications.log_links(database, "https://example.org/job/77")
        with connect_db(database) as db:
            assert db.execute("SELECT action FROM feedback").fetchall() == [("applied",)]
            db.execute("UPDATE job_availability SET status='closed'")
        assert not contacts.research(database, [1], SETTINGS.zone)[0].profile
    asyncio.run(run())


def test_correction_and_replacement_no_labels(database, suggestions):
    assert outreach.record(database, 1, suggestions.profile, "wrong person", "one")
    assert not outreach.record(database, 1, suggestions.profile, "wrong person", "one")
    next_lead = contacts.research(database, [1], ZONE)[0]
    assert next_lead.name == "Bob Example"
    with connect_db(database) as db:
        assert db.execute("SELECT value FROM contact_feedback").fetchall() == [("wrong person",)]
        assert not db.execute("SELECT * FROM feedback").fetchall()
        assert not db.execute("SELECT * FROM card_ratings").fetchall()
