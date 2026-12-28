from contextlib import nullcontext
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json

import httpx
import pytest

from jobagent import discord_bot, outreach, today
from jobagent.cli import main
from jobagent.db import SCORE_REVISION, connect_db, database_counts, save_discord_feedback, save_job_score, save_jobs
from jobagent.pipeline.descriptions import experience_minimum, experience_requirement
from jobagent.pipeline.filters import load_filter_policy
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.triage import triage_database
from jobagent.providers.local import LocalModel, LocalModelError, local_base_url


def _args(database, sample_data):
    return [
        "--data-dir", str(database.parent), "triage",
        "--config", str(sample_data.parent / "config.yaml"),
        "--profile", str(sample_data / "master_resume.yaml"),
    ]


def mock_scorer(monkeypatch, *, on_score=None, work=7, fit=8):
    requests = []

    class Fixture:
        fingerprint = "a" * 64

        def predict(self, context, item):
            requests.append((context, item))
            if on_score:
                on_score()
            return {"work": [float(i == work) for i in range(1, 11)],
                    "fit": [float(i == fit) for i in range(1, 11)]}

    monkeypatch.setattr("jobagent.providers.nemotron.worker", lambda _: nullcontext(Fixture()))
    return requests


def test_twenty_fixture_postings_save_valid_scores(database, postings, sample_data, monkeypatch, capsys):
    posting = Job(**postings[0])
    assert save_jobs(database, [
        replace(posting, url=f"https://example.com/jobs/{index}", dedupe_key=f"fixture-{index}")
        for index in range(20)
    ]) == 20
    requests = mock_scorer(monkeypatch)

    assert main([*_args(database, sample_data), "--all"]) == 0
    assert "queued 20, saved 20 scores, failed 0" in capsys.readouterr().out
    assert database_counts(database)["job_scores"] == 20
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("SELECT DISTINCT model, track, fit, work_alignment FROM job_scores").fetchall() == [
            ("nemotron-3.5-decision-8b-r8", "da", 8, 7)
        ]
    assert main(_args(database, sample_data)) == 0
    assert "queued 0" in capsys.readouterr().out
    assert len(requests) == 20


def test_concurrent_runs_score_each_job_in_the_tier_once(database, postings, sample_data, monkeypatch):
    base = Job(**postings[0])
    save_jobs(database, [replace(base, company=f"River {i}", title=f"Data Analyst {i}", url=f"https://example.test/{i}", dedupe_key=str(i)) for i in range(8)])
    requests = mock_scorer(monkeypatch)
    def review(_):
        return triage_database(database, sample_data.parent / "config.yaml", sample_data / "master_resume.yaml")
    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = list(pool.map(review, range(2)))
    assert sorted(r.queued for r in runs) == [0, 8] and all(r.shortlist_full for r in runs)
    assert len(requests) == 8


def test_nationwide_offices_use_identical_model_inputs_and_thresholds(database, postings, sample_data, monkeypatch):
    base = Job(**postings[0])
    save_jobs(database, [replace(base, location=place, url=f"https://example.test/{i}", dedupe_key=str(i))
                         for i, place in enumerate(("Oakland", "Indianapolis (Hybrid)", "New Orleans"))])
    requests = mock_scorer(monkeypatch, work=7, fit=7)
    assert main(_args(database, sample_data)) == 0
    assert len(requests) == 3 and all(request == requests[0] for request in requests)
    with connect_db(database, read_only=True) as db:
        scores = db.execute("SELECT fit, work_alignment, json_extract(assessment,'$.match'), work_mode FROM job_scores").fetchall()
    assert [r[:3] for r in scores] == [(7, 7, 1)] * 3
    assert sum(r[3] == "hybrid" for r in scores) == 1


@pytest.mark.parametrize("location", ["Chennai, TN (Onsite)", "Remote, Georgia, USA", "North Wing", None])
def test_location_filter_precedes_any_model_call(database, postings, sample_data, monkeypatch, location):
    posting = replace(Job(**postings[0]), location=location)
    save_jobs(database, [posting])
    requests = mock_scorer(monkeypatch)

    assert main(_args(database, sample_data)) == 0
    assert requests == []
    assert database_counts(database)["job_scores"] == 0


@pytest.mark.parametrize(("requirement", "fit", "years"), [
    ("Minimum qualifications\nHave 8+ years of experimentation experience.", None, 8),
    ("Minimum qualifications\nHave 5+ years of experimentation experience.", 8, 5),
    ("Preferred experience\nHave 8+ years of experimentation experience.", 8, None),
    ("8+ years of experimentation experience or equivalent qualifications.", 8, None),
])
def test_explicit_experience_minimum_filters_before_model_calls(database, postings, sample_data, monkeypatch, requirement, fit, years):
    posting = Job(**postings[0])
    save_jobs(database, [replace(posting, raw_text=f"{posting.raw_text}\n{requirement}")])
    requests = mock_scorer(monkeypatch)

    assert main(_args(database, sample_data)) == 0
    with connect_db(database, read_only=True) as connection:
        row = connection.execute("SELECT fit, years_required FROM job_scores").fetchone()
    assert row == (None if fit is None else (fit, years))
    assert bool(requests) == (fit is not None)


@pytest.mark.parametrize(("text", "expected"), [
    ("Must haves\n8+ years of relevant experience.\n2 years of experience writing SQL.", 8),
    ("Preferred qualifications\n8+ years of relevant experience.\nMust haves\n4–6 years of experience.", 4),
    ("Requirements\nYou must have at least 5 years building analytics tools.", 5),
    ("10 years of experience preferred; 4 years of experience required.", 4),
    ("Have 8+ years of experience or equivalent qualifications.", None),
    ("8 years of experience with a bachelor's or 4 years with a master's.", 4),
    ("8 years of experience in consulting\nor equivalent qualifications.", None),
    ("About the company\n12 years of experience in retail.\nQualifications\n4 years of experience in analytics.", 4),
    ("Nice-to-haves\n8+ years of relevant experience.", None),
])
def test_experience_requirements_distinguish_mandatory_and_preferred(text, expected):
    requirement = experience_requirement(text)
    assert experience_minimum(text) == (requirement[0] if requirement else None) == expected
    if requirement:
        assert requirement[1] in text


def test_legacy_custom_config_and_private_rubric_need_no_edits(database, postings, sample_data, monkeypatch):
    config = json.loads((sample_data.parent / "config.yaml").read_text())
    del config["selection"]["maximum_required_experience_years"]
    del config["selection"]["score_scale"]
    config["selection"].update(minimum_work_alignment=3, minimum_resume_fit=4)
    config_path = database.parent / "config.yaml"
    config_path.write_text(json.dumps(config))
    rubric = database.parent / "rubrics" / "da.md"
    rubric.parent.mkdir()
    rubric.write_text("Give a 4 to recurring experimentation.")
    profile = json.loads((sample_data / "master_resume.yaml").read_text())
    del profile["experience_years_upper_bound"]
    profile_path = database.parent / "master_resume.yaml"
    profile_path.write_text(json.dumps(profile))
    posting = Job(**postings[0])
    save_jobs(database, [replace(posting, raw_text=f"{posting.raw_text}\nMust haves\n5+ years of analytics experience."),
                         replace(posting, url="https://example.org/senior", dedupe_key="senior",
                                 raw_text="Must haves\n8+ years of analytics experience.")])
    requests = mock_scorer(monkeypatch)
    assert main(["--data-dir", str(database.parent), "triage", "--config", str(config_path)]) == 0
    prompt = requests[0][0]["rubrics"]["da"]
    assert rubric.read_text() in prompt and "intermediate grades" in prompt
    with connect_db(database, read_only=True) as db:
        assert db.execute("SELECT work_alignment, fit, years_required FROM job_scores").fetchall() == [(7, 8, 5)]


def test_reasoning_only_completion_explains_how_to_retry():
    def respond(request):
        assert json.loads(request.content)["reasoning_effort"] == "none"
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "length",
            "message": {"content": "", "reasoning_content": "Fixture reasoning"},
        }]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        model = LocalModel(client, "http://127.0.0.1:8080/v1", "fixture-local")
        with pytest.raises(LocalModelError, match="Restart llama-server with --reasoning off"):
            model.complete("Fixture posting", {"type": "object"})


def test_context_size_error_suggests_increasing_server_context():
    def respond(request):
        return httpx.Response(400, json={"error": {"type": "exceed_context_size_error"}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        model = LocalModel(client, "http://127.0.0.1:8080/v1", "fixture-local")
        with pytest.raises(LocalModelError, match="Increase llama-server's context with -c"):
            model.complete("Fixture posting", {"type": "object"})


@pytest.mark.parametrize("url", [
    "https://example.com/v1",
    "http://localhost.example.com/v1",
    "http://localhost@example.com/v1",
    "http://user@localhost/v1",
])
def test_resume_profile_cannot_be_sent_to_nonlocal_endpoints(url):
    with pytest.raises(ValueError, match="local HTTP"):
        local_base_url(url)


def _delivered(database, postings, now, *, count=1, days=1):
    """Old postings with a recent close-match receipt and a retired ownership limit."""
    line = "Proficiency with Git version control and code review."
    body = f"Responsibilities\n{postings[0]['raw_text']}\n{line}"
    check = dict(requirement=line, support="missing", gap="ownership", type="duty")
    score = dict(track="da", work_alignment=7, fit=7, work_mode="remote", years_required=None,
                 reason="Fixture cap", evidence=[], flags=[], assessment=dict(criteria_version=6, checks=[check]))
    for i in range(count):
        job = replace(Job(**postings[0]), title=f"Data Analyst {i}", url=f"https://rainline.example/archive/{i}",
                      posted_at=(now - timedelta(days=90)).isoformat(), dedupe_key=f"archive-{i}", raw_text=body)
        assert save_jobs(database, [job]) == 1
        assert save_job_score(database, i + 1, "fixture-local", score)
        delivered = now - timedelta(days=days + i // 3)
        with connect_db(database) as db:
            db.execute("UPDATE job_scores SET score_revision=5 WHERE job_id=?", (i + 1,))
            db.execute("INSERT INTO stretch_picks VALUES(?,?,?,?,?)", (
                i + 1, str(delivered.astimezone(outreach.ZONE).date()), i % 3 + 1, str(301 + i), delivered.isoformat()))
    return job, score


@pytest.mark.parametrize("block", [
    "undelivered", "old", "future", "closed", "expired", "unverified earlier",
    "skip", "applied", "linked", "legacy", "stage", "tracked", "contacted", "already checked",
])
def test_only_visible_undecided_jobs_can_upgrade(database, sample_data, postings, block):
    now = datetime(2026, 12, 18, 3, tzinfo=UTC)
    config = sample_data.parent / "config.yaml"
    policy = load_filter_policy(config)
    day = policy.pick_date(now)
    days = {"old": 15, "future": -1}.get(block, 1)
    job, score = _delivered(database, postings, now, days=days)
    with connect_db(database) as db:
        if block == "undelivered":
            db.execute("UPDATE stretch_picks SET delivered_at=NULL,discord_message_id=NULL")
        elif block in ("closed", "unverified earlier"):
            db.execute("INSERT INTO job_availability SELECT id,url,?,'test',url,0,0,NULL FROM jobs", (block.split()[0],))
        elif block == "expired":
            job = replace(job, expires_at=int(now.timestamp()))
            db.execute("UPDATE jobs SET expires_at=?", (job.expires_at,))
        elif block in ("applied", "skip"):
            db.execute("INSERT INTO feedback(job_id,action) VALUES(1,?)", (block,))
        elif block == "linked":
            db.execute("INSERT INTO application_links(link_key,url,job_id) VALUES('fixture',?,1)", (job.url,))
        elif block == "legacy":
            db.execute("INSERT INTO older_applications VALUES('1')")
        elif block == "stage":
            db.execute("INSERT INTO application_events(ref,state,stamp) VALUES('1','interview',10)")
        elif block == "tracked":
            db.execute("INSERT INTO tracking_changes(receipt,ref,action,stamp,previous) VALUES('a','1','stage',1,'{}')")
        elif block == "contacted":
            db.execute("INSERT INTO contact_people(id,profile) VALUES(1,'example')")
            db.execute("INSERT INTO contact_openings(person,job_id,category,shared,state,suggested) "
                       "VALUES(1,1,'example','[]','contacted',0)")
        elif block == "already checked":
            db.execute("UPDATE job_scores SET score_revision=?", (SCORE_REVISION,))
    assert triage_database(database, config, sample_data / "master_resume.yaml", now=now,
                           rechecks_only=True, server=lambda _: pytest.fail("ineligible job")).queued == 0
    assert not save_job_score(database, 1, "fixture-local", dict(score, fit=9), visible_at=now,
                              expected_posting=job, pick_date=day)
    with connect_db(database) as db:
        assert db.execute("SELECT fit FROM job_scores").fetchall() == [(7,)]


def test_recheck_misses_refreshes_later_at_window_boundary_without_delivering(database, sample_data, postings,
                                                                           monkeypatch, capsys):
    now = datetime.now(UTC)
    policy = load_filter_policy(sample_data.parent / "config.yaml")
    job, score = _delivered(database, postings, now, days=14)
    day = policy.pick_date(now)
    assert save_discord_feedback(database, job_id=1, interaction_id="401", action="later") == ("later", True)
    assert not save_job_score(database, 1, "fixture-local", score, refresh_unshown=True, pick_date=day,
                              expected_posting=job)
    with connect_db(database) as db:
        receipt = db.execute("SELECT * FROM stretch_picks").fetchone()
        db.execute("INSERT INTO runs(kind,run_date,status,counts) VALUES('post',?,'succeeded','{}')", (day,))
    settings = discord_bot.DiscordSettings("fixture", 1, 2)
    notice = discord_bot._daily_notice(database, settings, now)[0]
    assert today.respond(database, policy, dict(action="list"), now=now)["earlier"][0]["close"]
    calls = mock_scorer(monkeypatch)
    assert main([*_args(database, sample_data), "--recheck-misses"]) == 0
    output = capsys.readouterr().out
    assert calls and "saved 1 scores" in output and "0 verified jobs available" in output
    assert main([*_args(database, sample_data), "--recheck-misses"]) == 0
    assert "queued 0" in capsys.readouterr().out
    with connect_db(database) as db:
        assert db.execute("SELECT * FROM stretch_picks").fetchall() == [receipt]
        assert not db.execute("SELECT * FROM picks").fetchall()
        assert db.execute("SELECT kind,run_date FROM runs WHERE kind!='inference'").fetchall() == [("post", day)]
        assert db.execute("SELECT score_revision,fit FROM job_scores ORDER BY score_revision").fetchall() == [(5, 7), (6, 8)]
    assert discord_bot._daily_notice(database, settings, now)[0] == notice
    row, = today.respond(database, policy, dict(action="list"), now=now)["earlier"]
    assert (row["id"], row["day"], row["decision"], row["close"]) == (1, receipt[1], "later", False)
    detail = today.respond(database, policy, dict(action="detail", id=1), now=now,
                           resume_path=sample_data / "master_resume.yaml")
    assert detail["fit"] == 8 and not detail["gaps"] and not detail["close"]


@pytest.mark.parametrize("action", ["applied", "skip", "later", "closed"])
def test_decision_during_close_match_inference_wins(database, postings, sample_data, monkeypatch, action):
    now = datetime.now(UTC)
    _delivered(database, postings, now, days=0)

    def answer():
        if action == "closed":
            with connect_db(database) as db:
                db.execute("INSERT INTO job_availability SELECT id,url,'closed','fixture',url,0,0,NULL FROM jobs")
        else:
            assert save_discord_feedback(database, job_id=1, interaction_id="new", action=action,
                                         reason="pay" if action == "skip" else None) == (action, True)

    mock_scorer(monkeypatch, on_score=answer)
    run = triage_database(database, sample_data.parent / "config.yaml", sample_data / "master_resume.yaml", now=now)
    assert run.queued == 1 and not run.failed and run.scored == (action == "later")
    with connect_db(database) as db:
        assert db.execute("SELECT fit FROM job_scores ORDER BY score_revision").fetchall() == ([(7,), (8,)] if action == "later" else [(7,)])
        if action != "closed":
            assert db.execute("SELECT action FROM feedback").fetchall() == [(action,)]
