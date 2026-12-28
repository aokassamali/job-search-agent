"""The one-time Qwen release uses only synthetic cards and a temporary inventory."""

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json

import pytest

from jobagent import applications, discord_bot, followups, outreach, today, tracking
from jobagent.cli import main
from jobagent.db import card_job, connect_db, save_discord_feedback, save_jobs
from jobagent.pipeline import availability, reviews, triage
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import delivery_picks, save_delivery, select_daily
from jobagent.release import KIND, release_undecided
from jobagent.scheduler import Pipeline
from test_discord_bot import FakeInteraction, _click, _legacy_card
from test_site import site_script

NOW = datetime.now(UTC)
DAY = NOW.astimezone(outreach.ZONE).date()


@pytest.fixture
def config(sample_data):
    return sample_data.parent / "config.yaml"


@pytest.fixture
def add(database, postings):
    def opening(i, *, rev=5, stretch=False, days=2, age=4, delivered=True, copy=None):
        job = replace(Job(**postings[0]), title=f"Data Analyst {copy or i}", company=f"Orchard {i}",
                      location="Seattle, WA", dedupe_key=str(i), url=f"https://orchard.example/jobs/{i}",
                      raw_text="Responsibilities\nAnalyze crop forecasts with Python and SQL.",
                      posted_at=(NOW - timedelta(hours=age*24)).isoformat())
        assert save_jobs(database, [job]) == 1
        if rev is None:
            return
        stamp = (NOW - timedelta(days=days)).isoformat()
        day = str(DAY - timedelta(days=days))
        with connect_db(database) as db:
            db.execute("""INSERT INTO job_scores(job_id,model,track,fit,work_alignment,score_revision,
                reason,evidence,flags,scored_at) VALUES(?,?,'da',8,8,?,'Fixture','[]','[]',?)""",
                       (i, f"model-{rev}", rev, stamp))
            if stretch:
                db.execute("INSERT INTO stretch_picks VALUES(?,?,?,?,?)",
                           (i, day, i%3+1, str(800+i), stamp if delivered else None))
            else:
                db.execute("INSERT INTO picks VALUES(?,?,'da',?,?,?,?)",
                           (i, day, i%3+1, str(800+i), rev, stamp if delivered else None))
    return opening


def receipts(database):
    with connect_db(database) as db:
        return {name: db.execute(f"SELECT * FROM {name} ORDER BY job_id").fetchall()
                for name in ("picks", "stretch_picks", "feedback", "job_scores")}


def test_preview_idempotence_revision_boundary_and_exact_undo(database, add, capsys):
    add(1, rev=0)
    add(2, rev=5)
    add(3, rev=6)
    add(4, rev=7)
    add(5, stretch=True)
    add(6, stretch=True, rev=6)
    add(7, rev=5, days=3, delivered=False)
    add(8, rev=4, days=65, age=70)
    with connect_db(database) as db:
        # Both kinds of delivery got an in-place score upgrade after their first showing.
        db.execute("""INSERT INTO job_scores(job_id,model,track,fit,work_alignment,score_revision,reason,evidence,flags)
            SELECT job_id,'new','da',9,8,6,'Upgraded','[]','[]' FROM job_scores WHERE job_id IN (2,5)""")
        db.execute("INSERT INTO feedback(job_id,action) VALUES(5,'later')")
    before = receipts(database)
    args = ["--data-dir", str(database.parent), "site", "release-undecided"]
    assert main(args) == 0
    assert "Would release 4 jobs" in capsys.readouterr().out and receipts(database) == before
    assert main([*args, "--yes"]) == 0
    assert "Released 4 jobs" in capsys.readouterr().out
    assert main([*args, "--yes"]) == 0
    assert "Released 0 jobs" in capsys.readouterr().out
    after = receipts(database)
    assert [p[0] for p in after["picks"]] == [3, 4, 7]
    assert [p[0] for p in after["stretch_picks"]] == [6]
    for key in ("feedback", "job_scores"):
        assert after[key] == before[key]
    with connect_db(database) as db:
        assert db.execute("SELECT kind FROM runs").fetchall() == [(KIND,)]
    assert main([*args, "--undo"]) == 0
    assert "Would restore 4 jobs" in capsys.readouterr().out and receipts(database) == after
    assert main([*args, "--undo", "--yes"]) == 0
    assert receipts(database) == before
    assert release_undecided(database, undo=True, yes=True) == 0


@pytest.mark.parametrize("state", ["applied", "skip", "pasted", "legacy", "tracked", "stage"])
def test_never_release_decided_or_tracked_jobs(database, add, state):
    add(1)
    with connect_db(database) as db:
        if state in ("applied", "skip"):
            db.execute("INSERT INTO feedback(job_id,action) VALUES(1,?)", (state,))
            db.execute("INSERT INTO feedback(job_id,action) VALUES(1,'later')")
        if state == "pasted":
            db.execute("INSERT INTO application_links(link_key,url,job_id) VALUES('test','https://orchard.example/jobs/1',1)")
        if state == "legacy":
            db.execute("INSERT INTO older_applications VALUES ('1')")
        if state == "tracked":
            followups.record(db, "1", "interested", "fixture", NOW, [])
        if state == "stage":
            db.execute("INSERT INTO application_events(ref,state,stamp) VALUES('1','interested',?)", (int(NOW.timestamp()),))
    before = receipts(database)
    assert release_undecided(database, yes=True) == 0 and receipts(database) == before


@pytest.mark.parametrize("stretch", [True, False])
def test_old_card_remains_actionable_and_decision_prevents_restore(database, add, config, stretch):
    add(1, stretch=stretch)
    add(2, days=3)
    async def run():
        message = _legacy_card(database, 1, stretch=stretch)
        assert release_undecided(database, yes=True) == 2
        assert card_job(database, message.id) == 1
        assert applications.rate_card(database, 1, 7, 8)
        await _click(message.view, "Applied", FakeInteraction(671, message))
    asyncio.run(run())
    assert receipts(database)["feedback"][0][1:3] == (1, "applied")
    assert release_undecided(database, yes=True, undo=True) == 1
    assert [p[0] for p in receipts(database)["picks"]] == [2]
    assert card_job(database, 1001) == 1
    assert any(job["ref"] == "1" and job["applied"] for job in tracking.snapshot(database, NOW, outreach.ZONE)["jobs"])


def test_exposure_survives_release_and_stale_notice_counts(database, config, add):
    add(1, days=0)
    add(2, days=0, stretch=True)
    add(3, days=0, rev=6)
    with connect_db(database) as db:
        db.execute("INSERT INTO runs(kind,run_date,status,counts) VALUES('post',?,'succeeded',?)",
                   (str(DAY), json.dumps(dict(picks=2, stretches=1))))
    assert release_undecided(database, yes=True) == 2
    listing = today.respond(database, load_filter_policy(config), {"action": "list"}, now=NOW)
    assert [job["id"] for job in listing["picks"]] == [3]
    assert not listing["earlier"] and not listing["previous"]
    notice = discord_bot._daily_notice(database, discord_bot.DiscordSettings("fixture", 1, 2), NOW)[0]
    assert "1 job is ready" in notice and "stretch" not in notice
    assert reviews.next_example(database, config, now=NOW) is None
    assert reviews.batch(database, config, now=NOW) == []
    assert receipts(database)["feedback"] == []


def score(database, config, sample_data, answers, **kwargs):
    calls = []
    class Scorer:
        fingerprint = "f"*64
        def predict(self, context, item):
            k = int(item["title"].split()[-1])
            calls.append(k)
            work, fit, odds = answers.get(k, (7, 7, .9))
            def distribution(mode):
                return [odds if i == mode else 1-odds if i == 2 else 0 for i in range(1, 11)]
            return {"work": distribution(work), "fit": distribution(fit)}
    result = triage.triage_database(database, config, sample_data/"master_resume.yaml", now=NOW,
                                    server=lambda _: nullcontext(Scorer()), **kwargs)
    assert not result.failed
    return result, calls


def test_released_first_one_seat_by_odds_even_with_three_new_matches(database, config, sample_data, add):
    add(1, rev=None, age=.1)
    add(2, rev=None, age=.1)
    add(3, rev=None, age=.1)
    add(4, days=4, age=18)
    add(5, stretch=True, days=1, age=2)
    add(6, rev=6, days=3)
    add(7, rev=None, age=.05, copy=5)
    first = str(DAY - timedelta(days=4))
    with connect_db(database) as db:
        db.execute("INSERT INTO feedback(job_id,action) VALUES(4,'later')")
    assert release_undecided(database, yes=True) == 2
    policy = load_filter_policy(config)
    assert [j["id"] for j in today.respond(database, policy, {"action":"list"}, now=NOW)["earlier"]] == [6]
    result, calls = score(database, config, sample_data, {4:(7, 7, .8), 5:(9, 9, .7)}, fresh_only=True)
    assert calls[:2] == [4, 5] and len(calls) == 6 and result.shortlist_full
    assert Pipeline(database, config, [], sample_data/"master_resume.yaml").vacancies(NOW, fresh_only=True) == (0, 3)
    selected, _ = delivery_picks(database, config, now=NOW, live_at=NOW)
    assert [p.job_id for p in selected.picks] == [4, 1, 2]
    assert not selected.stretches
    assert [p.job_id for p in select_daily(database, config, set(), now=NOW).picks] == [4, 1, 2]
    assert save_delivery(database, selected, NOW) == dict(picks=3, stretches=0)
    listing = today.respond(database, policy, {"action":"list"}, now=NOW)
    new = listing["picks"][0]
    assert new["id"] == 4 and new["secondLook"] == first and not new["decision"]
    assert not listing["picks"][1]["secondLook"]
    site_script("", """
        listing = fixture;
        assert.match(pickCard(card).textContent, /Second look.*First shown/);
        assert.ok(pickCard(card).textContent.includes(localDate(card.secondLook)));
    """, card=new, fixture=listing)
    tomorrow = NOW + timedelta(days=1)
    other, _ = delivery_picks(database, config, now=tomorrow, live_at=tomorrow)
    assert [p.job_id for p in other.picks] == [5, 3]
    assert save_delivery(database, other, tomorrow)["picks"] == 2
    assert release_undecided(database, yes=True, undo=True) == 0
    assert len(receipts(database)["feedback"]) == 1
    assert save_discord_feedback(database, job_id=4, interaction_id="new-later", action="later") == ("later", True)


def test_no_returning_pass_leaves_three_fresh_seats(database, config, sample_data, add):
    for i in range(1, 4):
        add(i, rev=None, age=.1)
    add(4, age=33)
    add(5, days=3)
    add(6, days=4)
    add(7, days=6)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET raw_text='Required qualifications\nActive CPA license.' WHERE id=6")
        db.execute("INSERT INTO job_availability SELECT id,url,'closed','fixture',url,0,?,NULL FROM jobs WHERE id=7",
                   (NOW.timestamp()+300,))
    assert release_undecided(database, yes=True) == 4
    result, calls = score(database, config, sample_data, {5:(8, 6, .6), 6:(9, 9, .9)}, all_eligible=True)
    assert calls == [5, 6, 1, 2, 3] and result.shortlist_full
    selected, _ = delivery_picks(database, config, now=NOW, live_at=NOW)
    assert [p.job_id for p in selected.picks] == [1, 2, 3]
    assert not selected.stretches


def test_link_failure_backfills_second_look_before_fresh(database, config, sample_data, add, monkeypatch):
    add(1, days=4)
    add(2, days=5)
    add(3, rev=None, age=.1)
    release_undecided(database, yes=True)
    monkeypatch.setattr(availability, "probe", lambda url, title, now:
                        availability.Availability("closed" if title.endswith("1") else "active", "fixture", url))
    score(database, config, sample_data, {1:(8, 7, .95), 2:(8, 8, .8)})
    selected = select_daily(database, config, set(), now=NOW)
    assert [p.job_id for p in selected.picks] == [2, 3]


def test_no_more_decisions_and_later_is_not_a_preference(database, add, config):
    add(1, days=0)
    policy = load_filter_policy(config)
    today.respond(database, policy, {"id": 1, "action": "later", "receipt": "later-now"}, now=NOW)
    before = receipts(database)["feedback"]
    assert release_undecided(database, yes=True) == 1
    listing = today.respond(database, policy, {"action":"list"}, now=NOW)
    assert listing["empty"] == "New jobs arrive at 7:00 AM."
    assert not listing["picks"] and not listing["earlier"] and not listing["previous"]
    assert receipts(database)["feedback"] == before
    site_script("", """
        showList(fixture, 0);
        assert.equal(nodes.headline.textContent, "New jobs arrive at 7:00 AM.");
        assert.equal(nodes.left.textContent, "");
    """, fixture=listing)


def test_contact_only_release_preserves_people_and_followups(database):
    from jobagent import demo
    config = demo.seed(database, now=NOW)
    policy = load_filter_policy(config)
    with connect_db(database) as db:
        db.execute("UPDATE picks SET score_revision=5 WHERE job_id=1")
        db.execute("UPDATE job_scores SET score_revision=5 WHERE job_id=1")
    job = today.respond(database, policy, {"action":"detail", "id":1}, now=NOW)
    card = job["people"][0]
    today.respond(database, policy, dict(action="contacted", id=1, channel="email",
                  receipt="contact-for-release", contact=card["id"], version=card["version"]), now=NOW)
    def people():
        return tracking.snapshot(database, NOW, policy.timezone)["contacts"]
    before = people()
    assert any(c["id"] == card["id"] and c["state"] == "contacted" and c["due"] for c in before)
    assert release_undecided(database, yes=True) == 1
    assert people() == before
    assert 1 not in [j["id"] for j in today.respond(database, policy, {"action":"list"}, now=NOW)["picks"]]
    assert [c.job.id for c in triage.scoring_queue(database, policy, NOW, fresh_only=True)[-2]] == [1]
    assert release_undecided(database, yes=True, undo=True) == 1
    assert people() == before


def test_decision_during_inference_wins(database, add, config, sample_data):
    add(1)
    assert release_undecided(database, yes=True) == 1
    class Scorer:
        fingerprint = "a"*64
        def predict(self, context, item):
            assert save_discord_feedback(database, job_id=1, interaction_id="skip-1", action="skip") == ("skip", True)
            return {"work": [0]*9+[1], "fit": [0]*9+[1]}
    result = triage.triage_database(database, config, sample_data/"master_resume.yaml", now=NOW,
                                    server=lambda _: nullcontext(Scorer()))
    assert result.scored == 0 and not select_daily(database, config, set(), now=NOW).picks
    assert release_undecided(database, yes=True, undo=True) == 0
    assert tracking.snapshot(database, NOW, outreach.ZONE)["jobs"][0]["skipped"]
