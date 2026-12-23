"""Local-day reminders, quiet applications, history and owner-safe reversals."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import sqlite3

import pytest

from jobagent import applications, contact_cards, demo, followups, outreach, service, today, tracking
from jobagent.db import connect_db, initialize_db, save_discord_feedback
from jobagent.pipeline.filters import load_filter_policy
from test_delivery import BOT_ID, SETTINGS, DailyChannel, deliver_daily, legacy_database, morning
from test_reviews import config
from test_site import TODAY, TRACKER, client, site_script

ZONE = outreach.ZONE
START = datetime(2026, 3, 6, 17, tzinfo=ZONE)  # Friday, before daylight saving
DUE = datetime(2026, 3, 13, 7, tzinfo=ZONE)
LINK = "https://example.org/job/77"


@pytest.fixture
def policy(config, monkeypatch):
    monkeypatch.delenv("JOBAGENT_FOLLOWUP_DAYS", raising=False)
    return load_filter_policy(config)


@pytest.fixture
def pick(database, suggestions, policy):
    with connect_db(database) as db:
        db.execute("UPDATE picks SET pick_date=?,delivered_at=?", (str(START.date()), START.isoformat()))
    return suggestions


def track(path, policy, now, action="list", **fields):
    return tracking.respond(path, policy, dict(action=action, **fields), now=now)


def job(path, policy, now, ref="1"):
    return next(j for j in track(path, policy, now)["jobs"] if j["ref"] == ref)


def decide(path, policy, action="applied", receipt="today-action"):
    return today.respond(path, policy, dict(action=action, id=1, receipt=receipt, reason="pay"), now=START)


def change(path, policy, now, action="stage", receipt="status-change", ref="1", **fields):
    current = job(path, policy, now, ref)
    return track(path, policy, now, action, receipt=receipt, ref=ref, version=current["version"], **fields)


def contact(path, policy, now, action="contacted", receipt="message-1", who=0):
    lead = sorted(track(path, policy, now)["contacts"], key=lambda c: c["id"])[who]
    return track(path, policy, now, "outreach", value=action, receipt=receipt, id=lead["id"],
                 version=lead["version"], channel="email")


def test_wide_applied_opens_first_visible_job_and_follows_it_between_groups(database):
    policy = load_filter_policy(demo.seed(database, now=DUE))
    before = track(database, policy, DUE)
    details = {ref: track(database, policy, DUE, "detail", ref=ref) for ref in ("6", "16", "15")}
    after = change(database, policy, DUE, ref="16", value="interview")
    moved = track(database, policy, DUE, "detail", ref="16")
    site_script("applied", """
        site.request = async q => {
          if (q.action === "detail") return details[q.ref];
          assert.equal(q.action, "stage");
          assert.equal(q.ref, "16");
          assert.equal(q.version, details["16"].version);
          details["16"] = moved;
          return after;
        };
        await loadTracking(before);
        assert.equal(openRef, "6");
        assert.equal(get("open-job").parentElement, nodes.board);
        const chosen = openings.find(o => o.job.ref==="16");
        assert.equal(chosen.job.group, "fresh");
        nodes.lane.scrollTop = 120;
        await chosen.button.onclick();
        assert.equal(get("open-job").scrolled, true);
        assert.equal(chosen.button["aria-expanded"], "true");
        assert.equal(nodes.lane.scrollTop, 120);
        await stageAction(chosen.job, "interview");
        assert.equal(openRef, "16");
        assert.equal(selectedOpening().job.group, "talking");
        assert.equal(selectedOpening().button["aria-expanded"], "true");
        assert.equal(detail.version, moved.version);
        assert.match(textContent(get("open-job")), /Lake Thread/);
        nodes.search.value = "noor";
        await nodes.search.oninput();
        assert.equal(openRef, "15");
        assert.doesNotMatch(textContent(get("open-job")), /Lake Thread/);
        assert.match(textContent(get("open-job")), /Cedar Finch/);
        const panel = get("open-job");
        screen.matches = false;
        screen.change();
        assert.equal(panel.parentElement.className, "entry");
        screen.matches = true;
        screen.change();
        assert.equal(panel.parentElement, nodes.board);
        assert.equal(nodes.search.value, "noor");
        window.scrollY = 80;
        await loadTracking(after, undefined, true);
        assert.equal(window.scrollY, 80);
        assert.equal(openRef, "15");
        nodes.search.value = "unmatched";
        await nodes.search.oninput();
        assert.equal(openRef, null);
        assert.equal(get("open-job"), undefined);
        assert.match(textContent(nodes.groups), /No matching applications/);
    """, wide=True, before=before, after=after, details=details, moved=moved)


def test_idle_applied_refocuses_same_action_on_same_job(database):
    policy = load_filter_policy(demo.seed(database, now=DUE))
    listing = track(database, policy, DUE)
    detail = track(database, policy, DUE, "detail", ref="6")
    site_script("applied", """
        site.request = async q => initial;
        await loadTracking(fixture);
        const copies = () => findAll(nodes.groups, "button").filter(b=>b.textContent==="Copy email");
        assert.equal(copies().length, 2);
        copies()[1].focus();
        nodes.lane.scrollTop = 90;
        await loadTracking(fixture, undefined, true);
        assert.equal(document.activeElement, copies()[1]);
        assert.deepEqual(document.activeElement.focusOptions, {preventScroll:true});
        const changed = structuredClone(fixture);
        changed.jobs.find(j=>j.ref==="6").group = "fresh";
        await loadTracking(changed, undefined, true);
        assert.equal(openRef, "6");
        assert.equal(copies().length, 1);
        assert.equal(document.activeElement, copies()[0]);
        assert.equal(nodes.lane.scrollTop, 90);
        await loadTracking(fixture, undefined, true);
        assert.equal(document.activeElement, copies()[1]);
        changed.jobs.find(j=>j.ref==="6").group = "due";
        changed.jobs.find(j=>j.ref==="15").group = "fresh";
        await loadTracking(changed, undefined, true);
        assert.equal(copies().length, 1);
        assert.equal(document.activeElement, nodes.lane);
        const nav = element("a");
        document.body.append(nav);
        nav.focus();
        await loadTracking(fixture, undefined, true);
        assert.equal(document.activeElement, nav);
    """, wide=True, fixture=listing, initial=detail)


@pytest.mark.parametrize("query", ["", "?job=21", "?job=123456"])
def test_wide_archive_first_or_linked_job(database, query):
    policy = load_filter_policy(demo.seed(database, now=DUE))
    data = track(database, policy, DUE)
    archive = [j for j in data["jobs"] if j["group"] == "archive"]
    first = max(archive, key=lambda j: j["ended"])["ref"]
    details = {ref: track(database, policy, DUE, "detail", ref=ref) for ref in (first, "21")}
    site_script("archive", """
        site.request = async q => details[q.ref];
        await loadTracking(fixture);
        assert.equal(openRef, expected);
        assert.equal(selectedOpening().button["aria-expanded"], "true");
        assert.equal(get("open-job").parentElement, nodes.board);
        assert.match(textContent(nodes.groups), /Skipped, Pay/);
        nodes.search.value="Willow";
        await nodes.search.oninput();
        assert.equal(openRef, "21");
        assert.match(textContent(get("open-job")), /Willow Metric/);
        await loadTracking({...fixture, jobs:[], contacts:[], undo:null});
        assert.equal(get("open-job"), undefined);
    """, wide=True, search=query, fixture=data, details=details, expected="21" if query == "?job=21" else first)


@pytest.mark.parametrize("void,reject", [(7, 30), (90, 365), (14, 0), (15, 39)])
def test_independent_settings(config, tmp_path, void, reject):
    raw = json.loads(config.read_text())
    raw.pop("followups", None)
    cfg = tmp_path / "settings.yaml"
    cfg.write_text(json.dumps(raw))
    default = load_filter_policy(cfg)
    assert (default.void_after_days, default.reject_after_days) == (14, 90)
    raw["followups"] = dict(void_after_days=void, reject_after_days=reject)
    cfg.write_text(json.dumps(raw))
    assert load_filter_policy(cfg) == replace(default, void_after_days=void, reject_after_days=reject)


@pytest.mark.parametrize("void,reject", [(6, 90), (91, 90), (0, 90), (False, 90), (14, 29),
                                         (14, 366), (14, -1), (14, False), (14, 90.0)])
def test_invalid_settings(config, tmp_path, void, reject):
    cfg = tmp_path / "settings.yaml"
    raw = json.loads(config.read_text())
    raw["followups"] = dict(void_after_days=void, reject_after_days=reject)
    cfg.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="followups"):
        load_filter_policy(cfg)


@pytest.mark.parametrize("person", [True, False])
def test_seven_am_notice_and_same_day_snooze(database, policy, pick, person):
    result = decide(database, policy)
    assert result["notice"] == "Moved to Applied. Reminder set for March 13."
    if person:
        contact(database, policy, START)
    kind = "person" if person else "reach"
    assert not outreach.inbox(database, DUE - timedelta(hours=8))
    entry, = outreach.inbox(database, DUE - timedelta(hours=7))
    assert entry["kind"] == kind and datetime.fromtimestamp(entry["due"], ZONE).hour == 9
    with connect_db(database) as db:
        db.execute("INSERT INTO runs(kind,run_date,status,counts) VALUES('post',?,'succeeded','{}')",
                   (str(DUE.date()),))
    channel = DailyChannel()
    channel.now = DUE
    asyncio.run(deliver_daily(channel, database, SETTINGS, DUE, BOT_ID))
    assert channel.posts[0].content == "<@101> 1 follow-up due.\nhttp://127.0.0.1:8791/"
    assert today.respond(database, policy, dict(action="list"), now=DUE)["due"] == 1
    assert track(database, policy, DUE, "badge") == {"due": 1}
    assert job(database, policy, DUE)["group"] == "due"
    if person:
        contact(database, policy, DUE, "snooze", "person-snooze")
    else:
        change(database, policy, DUE, "snooze")
    initialize_db(database)
    assert not outreach.inbox(database, DUE + timedelta(days=3))
    assert outreach.inbox(database, DUE + timedelta(days=4))[0]["date"] == "2026-03-17"
    with pytest.raises(ValueError, match="undo"):
        today.respond(database, policy, dict(action="undo", receipt="today-action", id=1), now=DUE)


def test_person_priority_whole_days_and_one_per_job(database, policy, pick):
    decide(database, policy)
    contact(database, policy, START + timedelta(days=4))
    contact(database, policy, START + timedelta(days=5), receipt="message-2", who=1)
    assert not outreach.inbox(database, DUE)
    due = START + timedelta(days=14)
    row = job(database, policy, due)
    assert row["void"] and row["group"] == "due" and row["next"]["kind"] == "person"
    assert len(outreach.inbox(database, due)) == 1
    contact(database, policy, due, "follow-up sent", "first-followup")
    assert len(outreach.inbox(database, due)) == 1
    contact(database, policy, due, "follow-up sent", "second-followup", who=1)
    row = job(database, policy, due)
    assert row["group"] == "void" and row["quietSince"] == "2026-03-06"
    assert row["rejectOn"] == "2026-06-18"


def test_disabled_and_custom_business_delays(database, pick, policy, monkeypatch):
    monkeypatch.setenv("JOBAGENT_FOLLOWUP_DAYS", "1")
    assert decide(database, policy)["notice"].endswith("March 9.")
    monkeypatch.setenv("JOBAGENT_FOLLOWUP_DAYS", "0")
    assert not job(database, policy, DUE)["next"]
    contact(database, policy, START)
    assert not outreach.inbox(database, DUE)
    assert job(database, policy, START + timedelta(days=14))["group"] == "void"


@pytest.mark.parametrize("action", ["declined", "closed", "replied", "positive reply", "referred", "conversation scheduled"])
def test_contact_news_and_the_owners_two_quiet_months(database, policy, pick, action):
    decide(database, policy)
    contact(database, policy, START)
    news = START + timedelta(days=5)
    contact(database, policy, news, action, "person-update")
    talks = action not in ("declined", "closed")
    assert job(database, policy, news)["group"] == ("talking" if talks else "fresh")
    assert not outreach.inbox(database, DUE)
    quiet = job(database, policy, START + timedelta(days=14))
    assert quiet["group"] == ("talking" if talks else "void")
    two_months = news + timedelta(days=61)
    quiet = job(database, policy, two_months)
    assert quiet["group"] == "void" and quiet["quietSince"] == str((news if talks else START).date())
    change(database, policy, two_months, value="interview")
    assert job(database, policy, two_months)["group"] == "talking"
    assert not followups.reject_silent(database, policy, two_months + timedelta(days=60))


@pytest.mark.parametrize("status", ["replied", "recruiter screen", "interview", "offer", "rejected", "accepted", "withdrawn"])
def test_versioned_status_stale_click_retry_and_undo(database, pick, policy, status):
    decide(database, policy)
    contact(database, policy, START)
    before = job(database, policy, DUE)
    request = dict(ref="1", value=status, version=before["version"], receipt="same-action")
    result = track(database, policy, DUE, "stage", **request)
    assert result["jobs"][0]["group"] == ("archive" if status in outreach.TERMINAL else "talking")
    assert not result["due"] and result["undo"]["receipt"] == "same-action"
    assert not track(database, policy, DUE, "stage", **request)["due"]
    stale = track(database, policy, DUE, "stage", **(request | dict(value="rejected", receipt="new-click")))
    assert stale["changed"] and stale["jobs"][0]["state"] == status
    with connect_db(database) as db:
        assert db.execute("SELECT state FROM application_events").fetchall() == [(status,)]
        assert not db.execute("SELECT 1 FROM contact_openings WHERE due IS NOT NULL").fetchone()
        assert not db.execute("SELECT 1 FROM card_ratings").fetchone()
        assert db.execute("SELECT action FROM feedback").fetchall() == [("applied",)]
    if status in outreach.TERMINAL or status == "offer":
        assert not followups.reject_silent(database, policy, DUE + timedelta(days=400))
    for _ in range(2):
        undone = track(database, policy, DUE, "undo", receipt="same-action")
        restored = undone["jobs"][0]["next"]
        assert undone["due"] == 1 and restored["version"] > before["next"]["version"]
        assert restored == dict(before["next"], version=restored["version"])
        assert undone["jobs"][0]["version"] != before["version"]
    assert not undone["stats"]["totals"]["Interviews"]


def test_undo_refused_after_another_status_or_contact(database, policy, pick):
    decide(database, policy)
    contact(database, policy, START)
    change(database, policy, DUE, value="interview")
    change(database, policy, DUE, value="offer", receipt="new-offer")
    with pytest.raises(ValueError, match="changed"):
        track(database, policy, DUE, "undo", receipt="status-change")
    contact(database, policy, DUE, "replied", "new-reply")
    with pytest.raises(ValueError, match="changed"):
        track(database, policy, DUE, "undo", receipt="new-offer")


def test_quiet_threshold_custom_rejection_and_no_page_writes(database, policy, pick):
    policy = replace(policy, void_after_days=8, reject_after_days=30)
    decide(database, policy)
    assert job(database, policy, DUE)["group"] == "due"
    assert job(database, policy, START + timedelta(days=8))["group"] == "void"  # Saturday
    limit = START.replace(hour=0) + timedelta(days=38)
    assert not followups.reject_silent(database, policy, limit - timedelta(seconds=1))
    assert job(database, policy, limit)["group"] == "void"
    assert not followups.reject_silent(database, replace(policy, reject_after_days=0), limit + timedelta(days=300))
    with ThreadPoolExecutor(3) as pool:
        assert sum(pool.map(lambda _: followups.reject_silent(database, policy, limit), range(3))) == 1
    data = track(database, policy, limit)
    archived, = data["jobs"]
    assert archived["final"] and archived["history"][-1]["automatic"]
    assert data["stats"]["totals"]["No reply for 30 days"] == 1
    assert data["stats"]["totals"]["Rejected"] == 0
    change(database, policy, limit, value="replied")
    assert job(database, policy, limit)["group"] == "talking"


def test_reply_saved_just_before_automatic_run_wins(database, pick, policy):
    decide(database, policy)
    limit = START + timedelta(days=104)
    change(database, policy, limit - timedelta(seconds=1), value="replied")
    assert not followups.reject_silent(database, policy, limit)
    assert job(database, policy, limit)["group"] == "talking"


def test_paste_snooze_and_history_follow_late_match(database, policy):
    raw = "https://example.org/job/other"
    data = track(database, policy, START, "log", urls=raw)
    entry, = data["jobs"]
    ref = entry["ref"]
    detail = track(database, policy, DUE, "detail", ref=ref)
    assert detail["url"] == raw and "sections" not in detail and detail["history"][0]["state"] == "applied"
    change(database, policy, DUE, "snooze", ref=ref)
    with connect_db(database) as db:
        db.execute("""INSERT INTO jobs(id,source,company,title,raw_text,url,dedupe_key)
                      VALUES(1,'lever','Example','Analyst','Study costs',?,'unique')""", (raw,))
        assert applications.index_link(db, 1, raw)
    saved = job(database, policy, DUE)
    assert saved["applied"] == str(START.date()) and saved["next"]["date"] == "2026-03-17"
    assert saved["history"] == detail["history"]
    assert len(applications.history(database)) == 1
    assert track(database, policy, DUE, "detail", ref="1")["sections"]


def test_reopened_skip_is_undecided_even_past_window(database, policy, pick):
    decide(database, policy, "skip")
    later = START + timedelta(days=123)
    change(database, policy, later, "reopen", receipt="open-skip")
    listing = today.respond(database, policy, dict(action="list"), now=later)
    assert not listing["picks"] and listing["earlier"][0]["decision"] is None
    assert not job(database, policy, later)["skipped"]
    track(database, policy, later, "undo", receipt="open-skip")
    assert job(database, policy, later)["skipped"]
    change(database, policy, later, "reopen", receipt="again-skip")
    assert save_discord_feedback(database, job_id=1, interaction_id="later-again", action="later") == ("later", True)
    assert not today.respond(database, policy, dict(action="list"), now=later)["earlier"]
    with connect_db(database) as db:
        assert db.execute("SELECT action FROM feedback ORDER BY id").fetchall() == [("skip",), ("later",)]
        assert db.execute("SELECT delivered_at FROM picks").fetchone() == (START.isoformat(),)


def test_automatic_failure_never_blocks_notice(database, morning, monkeypatch, caplog):
    def fail(*args):
        raise sqlite3.OperationalError("Private company name")
    monkeypatch.setattr(followups, "reject_silent", fail)
    tick, channel = morning
    assert tick() and len(channel.posts) == 1
    assert "archive check failed" in caplog.text and "Private company name" not in caplog.text


@pytest.mark.parametrize("version", [26, 27, 28])
def test_upgrade_keeps_old_applications_and_rolls_back(database, postings, version, monkeypatch, policy):
    legacy_database(database, postings, version)
    with connect_db(database) as db:
        if version > 26:
            from jobagent.db import _upgrade_delivery
            _upgrade_delivery(db)
        db.execute("DELETE FROM followup_upgrade")
        db.execute("DROP VIEW latest_decisions")
        db.execute("DROP VIEW active_changes")
        for table in ("older_applications", "tracking_undos", "tracking_changes", "followup_upgrade"):
            db.execute("DROP TABLE " + table)
        db.execute("ALTER TABLE today_decisions DROP COLUMN change_id")
        if version < 28:
            db.execute("DROP TABLE today_decisions")
            for table, columns in (("contact_people", ("owner_email", "owner_x")),
                                   ("contact_openings", ("slot", "edited", "card"))):
                for column in columns:
                    db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        # An existing outcome, a second open application and a private pasted link.
        applications._apply(db, 2, START.isoformat())
        db.execute("INSERT INTO application_links VALUES('tracker:example.org/open','https://example.org/open',NULL,?)",
                   (START.isoformat(),))
        link = outreach.suggest(db, 2, "https://example.org/people/sample", "peer", [], 100)
        db.execute("UPDATE contact_openings SET state='contacted',due=? WHERE id=?",
                   (int(DUE.replace(hour=9).timestamp()), link["id"]))
        db.execute("INSERT INTO contact_events(link,action,stamp) VALUES (?,'contacted',?)",
                   (link["id"], int(START.timestamp())))
        before = list(db.iterdump())
    original = followups.upgrade

    def fail(db):
        original(db)
        raise sqlite3.OperationalError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(followups, "upgrade", fail)
        with pytest.raises(sqlite3.OperationalError):
            initialize_db(database)
    with connect_db(database) as db:
        assert list(db.iterdump()) == before
        assert db.execute("PRAGMA user_version").fetchone()[0] == version
    initialize_db(database)
    with connect_db(database) as db:
        stamp, = db.execute("SELECT stamp FROM followup_upgrade").fetchone()
        assert db.execute("PRAGMA user_version").fetchone()[0] == 29
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    initialize_db(database)
    with connect_db(database) as db:
        assert db.execute("SELECT stamp FROM followup_upgrade").fetchall() == [(stamp,)]
    jobs = {j["ref"]: j for j in track(database, policy, DUE)["jobs"]}
    assert jobs["1"]["state"] == "interview" and jobs["3"]["skipped"]
    assert jobs["2"]["next"]["due"] == DUE.replace(hour=9).timestamp()
    assert jobs["tracker:example.org/open"]["next"] is None
    assert job(database, policy, START + timedelta(days=20), "tracker:example.org/open")["group"] == "void"


def test_archive_retention_restarts_only_on_a_new_final_date(database, policy, pick):
    decide(database, policy)
    change(database, policy, DUE, value="rejected")
    later = DUE + timedelta(days=89)
    change(database, policy, later, value="replied", receipt="news-late")
    with connect_db(database) as db:
        contact_cards.prune(db, later + timedelta(days=3))
    assert pick.name in str(track(database, policy, later + timedelta(days=3)))
    change(database, policy, later + timedelta(days=4), value="withdrawn", receipt="last-final")
    with connect_db(database) as db:
        contact_cards.prune(db, later + timedelta(days=94))
    assert pick.name not in str(track(database, policy, later + timedelta(days=94)))


def test_startup_catchup_and_daily_before_count(database, pick, policy, config, monkeypatch):
    from types import SimpleNamespace
    from jobagent.discord_bot import DiscordSettings
    from jobagent.scheduler import Pipeline

    decide(database, policy)
    limit = START + timedelta(days=105)
    events = []
    monkeypatch.setattr(service, "load_discord_settings", lambda env: DiscordSettings("fake", 1, 2))
    monkeypatch.setattr(followups, "catch_up", lambda *args: events.append("startup"))

    async def run(*args):
        events.append("work")
        return True

    monkeypatch.setattr(service, "_run", run)
    assert service.run_service(SimpleNamespace(db=database, config=config, schedule=SimpleNamespace(zone=ZONE)), once=True)
    assert events == ["startup", "work"]
    monkeypatch.setattr(followups, "catch_up", followups.reject_silent)
    pipe = Pipeline(database, config, [], config)
    with connect_db(database) as db:
        db.execute("INSERT INTO runs(kind,run_date,status,counts) VALUES('post',?,'succeeded','{}')",
                   (str(limit.date()),))
    async def notify(now):
        assert job(database, policy, now)["state"] == "rejected"
        events.append("notice")
        return "42"
    asyncio.run(pipe.tick(notify, clock=lambda: limit))
    assert events[-1] == "notice"


def test_http_pick_to_late_reply_reopen_and_undo(database, pick, config, policy, monkeypatch):
    class Clock(datetime):
        instant = START

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    for module in (today, tracking):
        monkeypatch.setattr(module, "datetime", Clock)
    with client(database, config) as http:
        def call(action, endpoint=TRACKER, **fields):
            result = http.post(endpoint, json=dict(action=action, **fields))
            assert result.is_success, result.text
            return result.json()

        def current():
            return call("list")["jobs"][0]

        assert call("list", TODAY)["picks"][0]["id"] == 1
        call("applied", TODAY, id=1, receipt="saved-application")
        person = call("detail", ref="1")["people"][0]
        call("outreach", value="contacted", channel="X", receipt="saved-message",
             id=person["id"], version=person["version"])
        Clock.instant = DUE
        assert current()["next"]["kind"] == "person"
        assert call("list", TODAY)["due"] == 1
        Clock.instant = START + timedelta(days=14)
        assert current()["void"] and current()["group"] == "due"
        Clock.instant = START + timedelta(days=104)
        assert followups.reject_silent(database, policy, Clock.instant) == 1
        archived = current()
        assert archived["group"] == "archive" and not archived["next"]
        assert call("detail", ref="1")["history"][-1]["label"] == "No reply for 3 months"
        assert call("list")["stats"]["totals"]["No reply for 3 months"] == 1
        call("stage", ref="1", version=archived["version"], value="replied", receipt="late-reply")
        assert current()["group"] == "talking"
        stale = call("reopen", ref="1", version=archived["version"], receipt="tab-click")
        assert stale["changed"] and stale["jobs"][0]["group"] == "talking"
        call("stage", ref="1", version=current()["version"], value="rejected", receipt="sent-rejection")
        assert call("list")["stats"]["totals"]["Rejected"] == 1
        call("reopen", ref="1", version=current()["version"], receipt="reopen-this")
        assert current()["group"] == "fresh" and current()["applied"] == str(START.date())
        call("undo", receipt="reopen-this")
        assert current()["state"] == "rejected" and current()["group"] == "archive"


def test_automatic_rejection_requires_reopen_and_stays_fresh_next_run(database, policy, pick):
    decide(database, policy)
    contact(database, policy, START)
    limit = START + timedelta(days=104)
    assert followups.reject_silent(database, policy, limit) == 1
    archived = track(database, policy, limit)
    assert not archived["undo"] and "automaticUndo" not in archived["jobs"][0]
    with connect_db(database) as db:
        receipt, = db.execute("SELECT receipt FROM application_events WHERE state='rejected'").fetchone()
    with pytest.raises(ValueError, match="undo"):
        track(database, policy, limit, "undo", receipt=receipt)
    result = change(database, policy, limit, "reopen")
    restored, = result["jobs"]
    assert restored["group"] == "fresh" and restored["quietSince"] == str(limit.date())
    assert restored["next"]["date"] > str(limit.date())
    assert not result["stats"]["totals"]["No reply for 3 months"]
    tomorrow = limit + timedelta(days=1)
    assert followups.reject_silent(database, policy, tomorrow) == 0
    assert job(database, policy, tomorrow)["group"] == "fresh"


def test_reply_stops_all_reminders_and_undo_recovers_both(database, policy, pick):
    decide(database, policy)
    contact(database, policy, START)
    contact(database, policy, START, receipt="other-person", who=1)
    changed = contact(database, policy, DUE, "replied", "reply-action")
    assert changed["jobs"][0]["group"] == "talking" and not changed["due"]
    with connect_db(database) as db:
        assert db.execute("SELECT count(*) FROM contact_openings WHERE due IS NOT NULL").fetchone()[0] == 0
    undone = track(database, policy, DUE, "undo", receipt="reply-action")
    assert undone["due"] == 1 and undone["stats"]["totals"]["Replies"] == 0
    with connect_db(database) as db:
        assert db.execute("SELECT count(*) FROM contact_openings WHERE due IS NOT NULL").fetchone()[0] == 2
    details = track(database, policy, DUE, "detail", ref="1")
    assert all(p["history"][-1]["action"] == "contacted" for p in details["people"])


def test_news_and_snooze_dates_across_the_new_year(database, policy, pick):
    end = datetime(2026, 12, 28, 17, tzinfo=ZONE)
    with connect_db(database) as db:
        db.execute("UPDATE picks SET pick_date=?,delivered_at=?", (str(end.date()), end.isoformat()))
    saved = today.respond(database, policy, dict(action="applied", receipt="holiday-apply", id=1), now=end)
    assert saved["notice"] == "Moved to Applied. Reminder set for January 4, 2027."
    changed = change(database, policy, end + timedelta(days=7), "snooze")
    assert changed["notice"] == "Reminder set for January 6."
    assert changed["jobs"][0]["next"]["date"] == "2027-01-06"


def test_closing_conversation_keeps_previous_news_date(database, policy, pick):
    decide(database, policy)
    contact(database, policy, START)
    contact(database, policy, DUE, "replied", "got-reply")
    contact(database, policy, DUE + timedelta(days=1), "closed", "end-conversation")
    row = job(database, policy, START + timedelta(days=14))
    assert row["group"] == "fresh" and not row["next"]
    assert row["quietSince"] == str(DUE.date())
    assert job(database, policy, DUE + timedelta(days=14))["group"] == "void"


def test_posting_closure_matters_only_before_applying(database, policy, pick):
    contact(database, policy, START)
    assert job(database, policy, DUE)["group"] == "due"
    with connect_db(database) as db:
        db.execute("UPDATE job_availability SET status='closed' WHERE job_id=1")
    assert not outreach.inbox(database, DUE)
    # Closed picks from earlier days are no longer shown on Today.
    assert applications.log_links(database, LINK, now=DUE).added == 1
    assert job(database, policy, DUE)["group"] == "due"
    assert outreach.inbox(database, DUE)[0]["kind"] == "person"


def test_unmatched_link_archive_late_reply_and_undo(database, policy):
    entry, = track(database, policy, START, "log", urls=LINK)["jobs"]
    ref = entry["ref"]
    assert job(database, policy, DUE, ref)["next"]["kind"] == "reach"
    assert job(database, policy, START + timedelta(days=14), ref)["group"] == "void"
    limit = START + timedelta(days=104)
    assert followups.reject_silent(database, policy, limit) == 1
    assert job(database, policy, limit, ref)["state"] == "rejected"
    change(database, policy, limit, ref=ref, value="replied")
    assert job(database, policy, limit, ref)["group"] == "talking"
    track(database, policy, limit, "undo", receipt="status-change")
    again = job(database, policy, limit, ref)
    assert again["group"] == "archive" and again["history"][-1]["automatic"]


def all_applications_rate(stats, measure):
    row, = [r for r in stats["rates"] if r["section"] == "Outcomes"
            and r["label"] == "All applications" and r["measure"] == measure]
    return row["count"], row["total"]


@pytest.mark.parametrize("stage,total", [("interview", "Interviews"), ("recruiter screen", "Screens")])
def test_multiple_rounds_reset_quiet_days_and_count_one_job(database, policy, pick, stage, total):
    first = datetime(2026, 3, 1, 17, tzinfo=ZONE)
    second = datetime(2026, 3, 8, 7, tzinfo=ZONE)
    applications.log_links(database, LINK, now=first)
    change(database, policy, first, value=stage)
    same_day = first + timedelta(hours=6)  # Already tomorrow in UTC.
    assert not job(database, policy, same_day)["canRepeat"]
    with pytest.raises(ValueError, match="different"):
        change(database, policy, same_day, value=stage, receipt="duplicate-round")
    assert job(database, policy, second)["canRepeat"]
    for _ in range(2):
        result = change(database, policy, second, value=stage, receipt="next-round")
    latest, = result["jobs"]
    assert [e["state"] for e in latest["history"]] == ["applied", stage, stage]
    assert latest["quietSince"] == "2026-03-08" and not latest["canRepeat"]
    assert result["stats"]["totals"][total] == 1
    assert all_applications_rate(result["stats"], stage) == (1, 1)
    assert job(database, policy, second + timedelta(days=13))["group"] == "talking"
    assert job(database, policy, second + timedelta(days=14))["group"] == "void"
    undo = track(database, policy, second, "undo", receipt="next-round")
    assert undo["jobs"][0]["quietSince"] == "2026-03-01"


@pytest.mark.parametrize("stage", ["replied", "recruiter screen", "interview", "offer"])
def test_reply_preserves_stage_until_a_final_result(database, policy, pick, stage):
    decide(database, policy)
    change(database, policy, START, value=stage)
    news = START + timedelta(days=10)
    changed = change(database, policy, news, value="replied", receipt="new-news")
    current, = changed["jobs"]
    assert current["history"][-1]["state"] == "replied"
    assert current["state"] == stage and current["quietSince"] == str(news.date())
    assert job(database, policy, news + timedelta(days=13))["group"] == "talking"
    quiet = news + timedelta(days=14)
    assert job(database, policy, quiet)["group"] == ("talking" if stage == "offer" else "void")
    if stage == "offer":
        assert not followups.reject_silent(database, policy, news + timedelta(days=120))
    change(database, policy, quiet, value="replied", receipt="more-news")
    latest = job(database, policy, quiet)
    assert latest["state"] == stage and latest["group"] == "talking"
    assert latest["quietSince"] == str(quiet.date())
    change(database, policy, quiet, value="rejected", receipt="declined-job")
    late = change(database, policy, quiet, value="replied", receipt="late-reply")["jobs"][0]
    assert late["state"] == "replied" and late["group"] == "talking"


@pytest.mark.parametrize("result", ["rejected", "withdrawn", "accepted", "No reply for 3 months"])
def test_outcome_totals_and_rates_only_use_current_result(database, policy, pick, result):
    decide(database, policy)
    change(database, policy, START, value="recruiter screen", receipt="screen-first")
    change(database, policy, DUE, value="interview", receipt="interview-first")
    now = DUE + timedelta(days=104)
    automatic = result.startswith("No reply")
    if automatic:
        assert followups.reject_silent(database, policy, now) == 1
    else:
        change(database, policy, DUE, value="offer", receipt="made-offer")
        change(database, policy, now, value=result, receipt="final-result")
    stats = track(database, policy, now)["stats"]
    assert stats["totals"][result.capitalize()] == 1
    assert all_applications_rate(stats, result) == (1, 1)
    if result == "accepted":
        with pytest.raises(ValueError, match="Reopen"):
            change(database, policy, now, value="replied", receipt="accepted-reply")
        change(database, policy, now, "reopen")
    else:
        change(database, policy, now, value="replied")
    current = track(database, policy, now)["stats"]
    assert current["totals"][result.capitalize()] == 0
    assert all_applications_rate(current, result) == (0, 1)
    for stage, total in [("interview", "Interviews"), ("recruiter screen", "Screens"), ("offer", "Offers")]:
        expected = int(stage != "offer" or not automatic)
        assert current["totals"][total] == expected
        assert all_applications_rate(current, stage) == (expected, 1)
    undone = track(database, policy, now, "undo", receipt="status-change")["stats"]
    assert all_applications_rate(undone, result) == (1, 1)


def test_weekly_bars_show_zeroes_and_only_twelve_local_weeks(database, policy):
    assert track(database, policy, START)["stats"]["weeks"] == {}
    for number, days in enumerate((0, 1, 21, 77, 84, 121)):
        applications.log_links(database, f"https://example.org/job/{number}", now=START - timedelta(days=days))
    stats = track(database, policy, START)["stats"]
    assert stats["totals"]["Applied today"] == 1
    assert stats["totals"]["Applied this week"] == 2
    assert not {"Today", "This week"}.intersection(stats["totals"])
    monday = START.date() - timedelta(days=START.weekday())
    assert list(stats["weeks"]) == [str(monday - timedelta(weeks=i)) for i in range(12)]
    assert list(stats["weeks"].values()) == [2, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 1]
    assert stats["earlierApplications"] == 2
    assert stats["firstWeek"] < min(stats["weeks"])
    assert sum(stats["weeks"].values()) + stats["earlierApplications"] == stats["totals"]["Applications"]
