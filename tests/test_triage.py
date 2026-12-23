from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
import json

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import SCORE_REVISION, connect_db, database_counts, save_discord_feedback, save_job_score, save_jobs
from jobagent.pipeline.descriptions import experience_minimum, experience_requirement
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import select_daily
from jobagent.pipeline.triage import triage_database
from jobagent.providers.local import LocalModel, LocalModelError, local_base_url


def _mock_local_model(monkeypatch, answer=None):
    real_client = httpx.Client
    requests = []

    def handle(request):
        assert request.url.host == "127.0.0.1"
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "fixture-local"}]})
        assert request.url.path == "/v1/chat/completions"
        payload = json.loads(request.content)
        assert payload["model"] == "fixture-local"
        assert "tools" not in payload
        assert payload["reasoning_effort"] == "none"
        schema = payload["response_format"]["json_schema"]
        assert schema["strict"] is True
        fields = schema["schema"]["properties"]
        stage = "work" if "track" in fields else "qualifications" if "checks" in fields else "evidence"
        if "matches" in fields:
            stage = "fact_search"
        if stage == "evidence" and "\nRole: " in payload["messages"][-1]["content"]:
            stage = "scope"
        payload["stage"] = stage
        requests.append(payload)
        output = answer(stage, schema["schema"], requests) if answer else _answer(stage, schema["schema"])
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(output)}}]})

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr("jobagent.pipeline.triage.httpx.Client", client)
    return requests


def _answer(stage, schema, match="supported"):
    if stage == "fact_search":
        return {"matches": [[] for _ in range(schema["properties"]["matches"]["minItems"])]}
    if stage == "work":
        return {
            "track": "da", "work_mode": "remote", "work_alignment": 7,
            "reason": "The posting involves product experimentation.",
        }
    if stage in ("evidence", "scope"):
        count = schema["properties"]["verdicts"]["minItems"]
        rating = {"supported": True} if stage == "evidence" else {"support": "meets"}
        return {"verdicts": [{**rating, "reason": "The cited example supports the requirement."}] * count,
                **({"uncovered_requirement": None} if stage == "scope" else {})}
    criteria = schema["$defs"]["RequirementAssessment"]["properties"]["requirement"]["enum"]
    count = schema["properties"]["checks"]["minItems"]
    return {"checks": [
        {
            "requirement": index, "resume_id": "example-exp-01",
            "material_gap": None if match == "supported" else "scope",
        }
        for index in criteria[:count]
    ]}


def _args(database, sample_data):
    return [
        "--data-dir", str(database.parent), "triage",
        "--config", str(sample_data.parent / "config.yaml"),
        "--profile", str(sample_data / "master_resume.yaml"),
    ]


def _select(database, sample_data, capsys):
    assert main([
        "--data-dir", str(database.parent), "select", "--config", str(sample_data.parent / "config.yaml"),
        "--boards", str(sample_data / "companies.yaml"), "--json",
    ]) == 0
    return json.loads(capsys.readouterr().out)


def test_twenty_fixture_postings_save_valid_scores(database, postings, sample_data, monkeypatch, capsys):
    posting = Job(**postings[0])
    assert save_jobs(database, [
        replace(posting, url=f"https://example.com/jobs/{index}", dedupe_key=f"fixture-{index}")
        for index in range(20)
    ]) == 20
    requests = _mock_local_model(monkeypatch)

    assert main([*_args(database, sample_data), "--all"]) == 0
    assert "queued 20, saved 20 scores, failed 0" in capsys.readouterr().out
    assert database_counts(database)["job_scores"] == 20
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("SELECT DISTINCT model, track, fit, work_alignment FROM job_scores").fetchall() == [
            ("fixture-local", "da", 8, 7)
        ]
    assert main(_args(database, sample_data)) == 0
    assert "queued 0" in capsys.readouterr().out
    assert len(requests) == 80


def test_newest_first_uses_saved_scores_and_carries_unreviewed_jobs_to_tomorrow(database, postings, sample_data, monkeypatch):
    now = datetime.now(UTC).replace(microsecond=0)
    config = sample_data.parent / "config.yaml"
    profile = sample_data / "master_resume.yaml"
    base = Job(**postings[0])
    # Oldest inserted first. Job 6 has only a local discovery time.
    ages = [6, 4, 2, 1, .5, None, .25]
    for i, days in enumerate(ages, 1):
        posted = (now - timedelta(days=days)).isoformat() if days is not None else None
        assert save_jobs(database, [replace(base, posted_at=posted, title=f"Product Analyst {i}",
                         url=f"https://example.test/{i}", dedupe_key=str(i))]) == 1
    with connect_db(database) as conn:
        conn.execute("UPDATE jobs SET first_seen_at=? WHERE id=6", (now.isoformat(),))

    def score(fit, alignment):
        return dict(track="da", fit=fit, work_alignment=alignment, reason="Fixture.", evidence=[], flags=[],
                    years_required=None, work_mode="remote")

    assert save_job_score(database, 1, "fixture-local", score(10, 10))
    assert save_job_score(database, 3, "fixture-local", score(8, 6))
    _mock_local_model(monkeypatch)
    reviewed = []

    def grade(model, candidate, profile, rubrics, progress=None):
        i = candidate.job.id
        reviewed.append(i)
        rating = {5: (7, 10), 7: (10, 5)}.get(i, (8, 6))
        return score(*rating), [{"invalid_response": False}]

    monkeypatch.setattr("jobagent.pipeline.triage._score_job", grade)
    first = triage_database(database, config, profile, now=now)
    # Newly discovered but undated job 6 cannot displace a dated opening.
    assert (first.queued, first.scored) == (4, 4) and set(reviewed) == {2, 4, 5, 7}
    # Even before the first selection is reserved, neither a restart nor the older open job needs a model.
    assert triage_database(database, config, database.with_name("missing.yaml"), now=now).queued == 0
    assert [p.job_id for p in select_daily(database, config, set(), now=now).picks] == [4, 3, 2]
    assert triage_database(database, config, profile, now=now).queued == 0
    tomorrow = now + timedelta(days=1)
    assert triage_database(database, config, profile, now=tomorrow).scored == 1
    assert [p.job_id for p in select_daily(database, config, set(), now=tomorrow).picks] == [1, 6]
    assert reviewed.count(6) == 1 and len(reviewed) == 5


def test_parallel_review_with_one_open_slot_stops_on_first_passing_job(database, postings, sample_data, monkeypatch):
    base = Job(**postings[0])
    assert save_jobs(database, [replace(base, url=f"https://example.test/{i}", dedupe_key=str(i))
                                for i in range(8)]) == 8
    _mock_local_model(monkeypatch)
    config = sample_data.parent / "config.yaml"
    profile = sample_data / "master_resume.yaml"
    assert triage_database(database, config, profile, limit=2).scored == 2
    assert len(select_daily(database, config, set()).picks) == 2
    assert triage_database(database, config, profile).scored == 1
    assert len(select_daily(database, config, set()).picks) == 3
    assert database_counts(database)["job_scores"] == 3


def test_concurrent_review_runs_share_the_first_three_scores(database, postings, sample_data, monkeypatch):
    base = Job(**postings[0])
    save_jobs(database, [replace(base, url=f"https://example.test/{i}", dedupe_key=str(i)) for i in range(8)])
    requests = _mock_local_model(monkeypatch)
    def review(_):
        return triage_database(database, sample_data.parent / "config.yaml", sample_data / "master_resume.yaml")
    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = list(pool.map(review, range(2)))
    assert sorted(r.queued for r in runs) == [0, 3] and all(r.shortlist_full for r in runs)
    assert sum(r["stage"] == "work" for r in requests) == 3


def test_normal_triage_and_select_refresh_a_full_saved_shortlist(database, postings, sample_data, monkeypatch, capsys):
    posting = Job(**postings[0])
    doctorate = f"{posting.raw_text}\nQualifications\nA PhD in behavioral economics."
    for index, text in enumerate([posting.raw_text, doctorate, doctorate, posting.raw_text, posting.raw_text], 1):
        save_jobs(database, [replace(posting, raw_text=text, url=f"https://example.com/{index}", dedupe_key=str(index))])
    today = _select(database, sample_data, capsys)["date"]
    yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    with connect_db(database) as connection:
        connection.execute("""
            INSERT INTO job_scores (job_id, model, track, work_alignment, fit, reason, evidence)
            SELECT id, 'fixture-local', 'mle', 5, 4, 'Direct experience. Old evidence.', '[]' FROM jobs WHERE id != 4
        """)
        connection.executemany("""
            INSERT INTO picks (job_id, pick_date, track, rank, discord_message_id, delivered_at)
            VALUES (?1, ?2, 'mle', ?3, ?4, CASE WHEN ?4 IS NOT NULL THEN ?2 END)
        """, [(1, today, 3, "101"), (2, today, 1, None), (3, today, 2, None), (5, yesterday, 1, "105")])

    assert _select(database, sample_data, capsys)["picks"] == []
    _mock_local_model(monkeypatch)
    assert main(_args(database, sample_data)) == 0
    assert "queued 4, saved 4 scores, failed 0" in capsys.readouterr().out
    picks = _select(database, sample_data, capsys)["picks"]
    assert [pick["rank"] for pick in picks] == [1, 3]
    assert {pick["job_id"] for pick in picks} == {1, 4}
    assert all(pick["track"] == "da" and pick["fit"] == 8 and "Old evidence" not in pick["reason"] for pick in picks)

    with connect_db(database, read_only=True) as connection:
        assert connection.execute(
            "SELECT job_id, fit FROM job_scores WHERE score_revision = ? ORDER BY job_id", (SCORE_REVISION,),
        ).fetchall() == [(1, 8), (2, 3), (3, 3), (4, 8)]
        assert connection.execute("SELECT count(*) FROM job_scores WHERE score_revision = 0").fetchone() == (4,)
        assert connection.execute(
            "SELECT job_id, discord_message_id FROM picks WHERE discord_message_id IS NOT NULL ORDER BY job_id"
        ).fetchall() == [(1, "101"), (5, "105")]
    assert main(_args(database, sample_data)) == 0
    assert "queued 0" in capsys.readouterr().out
    assert _select(database, sample_data, capsys)["picks"] == picks


def test_feedback_while_upgrading_a_saved_pick_preserves_the_action(database, postings, sample_data, monkeypatch, capsys):
    save_jobs(database, [Job(**postings[0])])
    today = _select(database, sample_data, capsys)["date"]
    with connect_db(database) as connection:
        connection.execute("""
            INSERT INTO picks (job_id, pick_date, track, rank, discord_message_id, delivered_at) VALUES (1, ?1, 'da', 1, '101', ?1)
        """, (today,))
        connection.execute("""
            INSERT INTO job_scores (job_id, model, track, work_alignment, fit, reason, evidence)
            VALUES (1, 'fixture-local', 'da', 5, 4, 'Old evidence.', '[]')
        """)

    def answer(stage, schema, _):
        if stage == "work":
            assert save_discord_feedback(
                database, job_id=1, interaction_id="202", action="later",
            ) == ("later", True)
        return _answer(stage, schema)

    _mock_local_model(monkeypatch, answer)
    assert main(_args(database, sample_data)) == 0
    assert "queued 1, saved 0 scores, failed 0" in capsys.readouterr().out
    assert main(_args(database, sample_data)) == 0
    assert "queued 0" in capsys.readouterr().out
    assert _select(database, sample_data, capsys)["picks"] == []
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("SELECT score_revision, reason FROM job_scores").fetchall() == [(0, "Old evidence.")]
        assert connection.execute("SELECT job_id, action FROM feedback").fetchall() == [(1, "later")]


def test_qualification_review_reads_the_complete_profile_and_posting(database, postings, sample_data, monkeypatch):
    posting = Job(**postings[0])
    intro = "The role partners with the product team."
    late_requirement = "Experience with retail demand forecasting."
    description = f"{intro}\nResponsibilities\n{posting.raw_text}\n" + ("Supporting detail. " * 350)
    save_jobs(database, [replace(posting, raw_text=f"{description}\n{late_requirement}")])

    profile = json.loads((sample_data / "master_resume.yaml").read_text())
    late_fact = "Designed an evaluation process for the forecasting model."
    profile["bullets"].extend(
        {"id": f"fixture-entry-{index}", "text": late_fact}
        for index in range(9)
    )
    profile_path = database.parent / "profile.yaml"
    profile_path.write_text(json.dumps(profile))
    requests = _mock_local_model(monkeypatch)

    assert main([*_args(database, sample_data), "--profile", str(profile_path)]) == 0
    work, review, _, _ = requests
    assert "Work on product experiments or evaluation of machine learning systems." in work["messages"][-1]["content"]
    assert "example-exp-01" not in work["messages"][-1]["content"]
    prompt = review["messages"][-1]["content"]
    assert f'"fixture-entry-8": "{late_fact}"' in prompt
    assert intro in prompt and late_requirement in prompt
    assert database_counts(database)["job_scores"] == 1


def test_rescore_refreshes_only_eligible_unshown_postings(database, postings, sample_data, monkeypatch, capsys):
    posting = Job(**postings[0])
    save_jobs(database, [
        replace(posting, url=f"https://example.com/{index}", dedupe_key=f"fixture-{index}")
        for index in range(3)
    ])
    match = "partial"
    requests = _mock_local_model(monkeypatch, lambda stage, schema, _: _answer(stage, schema, match))
    args = _args(database, sample_data)
    assert main(args) == 0
    assert main(args) == 0
    assert len(requests) == 6

    with connect_db(database) as connection:
        connection.execute("INSERT INTO picks (job_id, pick_date, track, rank) VALUES (2, '2026-12-09', 'da', 1)")
        connection.execute("INSERT INTO feedback (job_id, action) VALUES (3, 'skip')")
    match = "supported"
    assert main([*args, "--rescore"]) == 0
    assert "queued 1, saved 1 scores, failed 0" in capsys.readouterr().out
    assert len(requests) == 10
    with connect_db(database, read_only=True) as connection:
        scores = connection.execute("SELECT job_id, fit FROM job_scores ORDER BY job_id").fetchall()
    assert scores == [(1, 8), (2, 4), (3, 4)]
    assert database_counts(database)["picks"] == database_counts(database)["feedback"] == 1


def test_rescore_does_not_replace_a_score_selected_during_inference(database, postings, sample_data, monkeypatch):
    posting = Job(**postings[0])
    save_jobs(database, [posting])

    def answer(stage, schema, calls):
        if len(calls) <= 2:
            return _answer(stage, schema, "partial")
        if stage == "qualifications":
            with connect_db(database) as connection:
                connection.execute("INSERT INTO picks (job_id, pick_date, track, rank) VALUES (1, '2026-12-09', 'da', 1)")
        return _answer(stage, schema)

    _mock_local_model(monkeypatch, answer)
    args = _args(database, sample_data)
    assert main(args) == 0
    assert main([*args, "--rescore"]) == 0
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("SELECT fit FROM job_scores").fetchall() == [(4,)]


def test_invented_criterion_is_rejected_then_retried(database, postings, sample_data, monkeypatch):
    posting = Job(**postings[0])
    save_jobs(database, [posting])

    def answer(stage, schema, calls):
        output = _answer(stage, schema)
        if stage == "qualifications" and len(calls) == 2:
            output["checks"][0]["requirement"] = 100
        return output

    requests = _mock_local_model(monkeypatch, answer)
    assert main(_args(database, sample_data)) == 0
    assert len(requests) == 5
    with connect_db(database, read_only=True) as connection:
        reason, evidence = connection.execute("SELECT reason, evidence FROM job_scores").fetchone()
    assert posting.raw_text in reason
    assert "Designed product experiments" in reason
    assert json.loads(evidence) == [posting.raw_text]
    trace_path, = (database.parent / "traces").glob("*.jsonl")
    work, failed, accepted, verified, scoped = [json.loads(line) for line in trace_path.read_text().splitlines()]
    assert work["stage"] == "work"
    assert failed["stage"] == accepted["stage"] == "qualifications"
    assert failed["attempt"] == 1 and failed["error"]
    assert accepted["attempt"] == 2 and accepted["error"] is None
    assert verified["stage"] == "evidence"
    assert scoped["stage"] == "scope"


def test_gap_retry_names_the_validation_problem_and_preserves_strict_scoring(
    database, postings, sample_data, monkeypatch,
):
    save_jobs(database, [Job(**postings[0])])

    def answer(stage, schema, calls):
        output = _answer(stage, schema)
        if stage == "qualifications":
            check = output["checks"][0]
            check["resume_id"] = None
            if len(calls) == 3:
                prompt = calls[-1]["messages"][-1]["content"]
                assert "Choose a material gap category for a requirement without resume evidence." in prompt
                check["material_gap"] = "method"
        return output

    requests = _mock_local_model(monkeypatch, answer)
    assert main(_args(database, sample_data)) == 0
    assert [r["stage"] for r in requests] == ["work", "qualifications", "qualifications"]
    with connect_db(database, read_only=True) as conn:
        assert conn.execute("SELECT fit FROM job_scores").fetchone()[0] < 8


@pytest.mark.parametrize("invalid", ["wrong-resume-id", "missing-resume-id", "disallowed-track", "invalid-gap"])
def test_invalid_assessment_is_never_saved(invalid, database, postings, sample_data, monkeypatch):
    posting = Job(**postings[0])
    save_jobs(database, [posting])

    def answer(stage, schema, _):
        output = _answer(stage, schema)
        if stage == "work":
            if invalid == "disallowed-track":
                output["track"] = "mle"
        elif invalid == "wrong-resume-id":
            output["checks"][0]["resume_id"] = "invented-project"
        elif invalid == "missing-resume-id":
            output["checks"][0]["resume_id"] = None
        else:
            output["checks"][0]["material_gap"] = " "
        return output

    requests = _mock_local_model(monkeypatch, answer)
    assert main(_args(database, sample_data)) == 1
    assert len(requests) == (2 if invalid == "disallowed-track" else 3)
    assert database_counts(database)["job_scores"] == 0


def test_location_filter_precedes_any_model_call(database, postings, sample_data, monkeypatch):
    posting = replace(Job(**postings[0]), location="Albany, NY (Onsite)")
    save_jobs(database, [posting])
    requests = _mock_local_model(monkeypatch)

    assert main(_args(database, sample_data)) == 0
    assert requests == []
    assert database_counts(database)["job_scores"] == 0


def test_important_gap_caps_fit_even_with_a_supported_requirement(database, postings, sample_data, monkeypatch):
    posting = Job(**postings[0])
    core = "Experience running product experiments."
    missing = "Experience building distributed streaming infrastructure."
    preferred = "Experience writing browser extensions."
    description = f"{posting.raw_text}\nQualifications\n{core}\n{missing}\nPreferred qualifications\n{preferred}"
    save_jobs(database, [replace(posting, raw_text=description)])

    def answer(stage, schema, calls):
        output = _answer(stage, schema)
        if stage == "qualifications":
            assert len(output["checks"]) == 2
            output["checks"][1].update(
                resume_id=None, material_gap="The candidate spent twenty years leading large-scale systems."
                if len(calls) == 2 else "scope",
            )
        return output

    _mock_local_model(monkeypatch, answer)
    assert main(_args(database, sample_data)) == 0
    with connect_db(database, read_only=True) as connection:
        fit, reason, evidence = connection.execute("SELECT fit, reason, evidence FROM job_scores").fetchone()
    assert fit == 6
    assert missing in reason
    assert "twenty years" not in reason
    assert json.loads(evidence) == [core, missing]


@pytest.mark.parametrize("reject_at", ["evidence", "scope"])
def test_top_fit_requires_relevant_evidence_for_the_full_requirement(
    database, postings, sample_data, monkeypatch, reject_at,
):
    posting = Job(**postings[0])
    requirement = "Strong software engineering skills, including proficiency in Python."
    save_jobs(database, [replace(posting, raw_text=f"{posting.raw_text}\nQualifications\n{requirement}")])

    def answer(stage, schema, calls):
        if stage == reject_at:
            assert requirement in calls[-1]["messages"][-1]["content"]
            assert "Designed product experiments" in calls[-1]["messages"][-1]["content"]
            assert schema["properties"]["verdicts"]["minItems"] == 2
            rating = {"supported": False} if stage == "evidence" else {"support": "missing"}
            return {"verdicts": [{**rating, "reason": "The cited work lacks engineering evidence."}] * 2}
        return _answer(stage, schema)

    requests = _mock_local_model(monkeypatch, answer)
    assert main(_args(database, sample_data)) == 0
    assert [request["stage"] for request in requests][-1] == reject_at
    with connect_db(database, read_only=True) as connection:
        fit, reason = connection.execute("SELECT fit, reason FROM job_scores").fetchone()
    assert fit == 2
    assert f"Evidence incomplete for “{requirement}”." in reason


@pytest.mark.parametrize(("requirement", "fit", "years"), [
    ("Minimum qualifications\nHave 8+ years of experimentation experience.", None, 8),
    ("Minimum qualifications\nHave 5+ years of experimentation experience.", 8, 5),
    ("Preferred experience\nHave 8+ years of experimentation experience.", 8, None),
    ("8+ years of experimentation experience or equivalent qualifications.", 8, None),
])
def test_explicit_experience_minimum_filters_before_model_calls(database, postings, sample_data, monkeypatch, requirement, fit, years):
    posting = Job(**postings[0])
    save_jobs(database, [replace(posting, raw_text=f"{posting.raw_text}\n{requirement}")])
    requests = _mock_local_model(monkeypatch)

    assert main(_args(database, sample_data)) == 0
    with connect_db(database, read_only=True) as connection:
        row = connection.execute("SELECT fit, years_required FROM job_scores").fetchone()
    assert row == (None if fit is None else (fit, years))
    assert bool(requests) == (fit is not None)


@pytest.mark.parametrize(("profile_years", "minimum", "fit"), [
    (None, 5, 7), (6.5, 5, 8), (4, 5, 7), (3, 5, 6), (2, 5, 5), (1, 5, 4), (None, 4, 7),
])
def test_search_ceiling_never_supplies_missing_candidate_experience(
    database, postings, sample_data, monkeypatch, capsys, profile_years, minimum, fit,
):
    posting = Job(**postings[0])
    required = f"{minimum}+ years of relevant work experience in analytics or finance."
    save_jobs(database, [replace(posting, raw_text=f"{posting.raw_text}\nQualifications\nMust haves\n{required}")])
    profile = json.loads((sample_data / "master_resume.yaml").read_text())
    if profile_years is None:
        del profile["experience_years_upper_bound"]
    else:
        profile["experience_years_upper_bound"] = profile_years
    path = database.parent / "profile.yaml"
    path.write_text(json.dumps(profile))
    _mock_local_model(monkeypatch)
    assert main([*_args(database, sample_data), "--profile", str(path)]) == 0
    capsys.readouterr()
    with connect_db(database, read_only=True) as db:
        years, score, reason, quotes, flags = db.execute(
            "SELECT years_required, fit, reason, evidence, flags FROM job_scores",
        ).fetchone()
    assert (years, score) == (minimum, fit)
    assert len(_select(database, sample_data, capsys)["picks"]) == int(fit >= 8)
    if fit < 8:
        assert required == json.loads(quotes)[0]
        assert f"at least {minimum} years" in reason
        assert ("tenure unverified" if profile_years is None else f"lists {profile_years:g} year") in reason
        assert any(f"at least {minimum} years" in gap for gap in json.loads(flags))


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
    requests = _mock_local_model(monkeypatch)
    assert main(["--data-dir", str(database.parent), "triage", "--config", str(config_path)]) == 0
    prompt = requests[0]["messages"][-1]["content"]
    assert rubric.read_text() in prompt and "intermediate grades" in prompt
    with connect_db(database, read_only=True) as db:
        assert db.execute("SELECT work_alignment, fit, years_required FROM job_scores").fetchall() == [(7, 7, 5)]


def test_recommendation_cites_substantive_work_instead_of_using_a_bullet_as_proof_of_tenure(
    database, postings, sample_data, monkeypatch,
):
    posting = Job(**postings[0])
    task = "Design controlled product experiments."
    text = f"{posting.raw_text}\nQualifications\n4 years of relevant experience.\n{task}"
    save_jobs(database, [replace(posting, raw_text=text)])
    _mock_local_model(monkeypatch)
    assert main(_args(database, sample_data)) == 0
    with connect_db(database, read_only=True) as db:
        fit, reason = db.execute("SELECT fit, reason FROM job_scores").fetchone()
    assert fit == 8 and task in reason and "Designed product experiments" in reason
    assert "4 years" not in reason


@pytest.mark.parametrize(("track", "verdicts", "expected_fit"), [
    ("other", [], 1),
    ("da", ["missing", "missing", "missing"], 2),
    ("da", ["partial", "missing", "missing"], 3),
    ("da", ["partial", "partial", "partial"], 4),
    ("da", ["meets", "partial", "missing"], 5),
    ("da", ["meets", "meets", "missing"], 6),
    ("da", ["meets", "meets", "partial"], 6),
    ("da", ["exceeds", "meets", "partial"], 7),
    ("da", ["meets", "meets", "meets"], 8),
    ("da", ["meets", "exceeds", "meets"], 9),
    ("da", ["exceeds", "exceeds", "meets"], 10),
])
def test_fit_scale_uses_scope_and_coverage(database, postings, sample_data, monkeypatch, track, verdicts, expected_fit):
    posting = Job(**postings[0])
    text = f"{posting.raw_text}\nQualifications\nDesign experiments.\nEvaluate results.\nRecommend product decisions."
    save_jobs(database, [replace(posting, raw_text=text)])

    def answer(stage, schema, _):
        result = _answer(stage, schema)
        if stage == "work":
            assert schema["properties"]["work_alignment"]["maximum"] == 10
            result.update(track=track, work_alignment=9)
        elif stage == "scope":
            result["verdicts"] = [
                {"support": support, "reason": "Assessed scope of the cited work."} for support in verdicts
            ]
        return result

    _mock_local_model(monkeypatch, answer)
    assert main(_args(database, sample_data)) == 0
    with connect_db(database, read_only=True) as db:
        alignment, fit, reason = db.execute("SELECT work_alignment, fit, reason FROM job_scores").fetchone()
    assert (alignment, fit) == (9, expected_fit)
    if "partial" in verdicts or "missing" in verdicts:
        assert "Designed product experiments" not in reason


@pytest.mark.parametrize(("section", "degree", "expected_fit"), [
    ("Qualifications", "A PhD in behavioral economics, or a related field.", 3),
    ("Preferred qualifications", "A PhD in behavioral economics.", 8),
    ("Qualifications", "A PhD in behavioral economics or equivalent experience.", 8),
    ("Qualifications", "A PhD or master's degree in behavioral economics.", 3),
])
def test_unambiguous_required_graduate_degree_caps_fit(
    database, postings, sample_data, monkeypatch, section, degree, expected_fit,
):
    posting = Job(**postings[0])
    save_jobs(database, [replace(posting, raw_text=f"{posting.raw_text}\n{section}\n{degree}")])
    requests = _mock_local_model(monkeypatch)

    assert main(_args(database, sample_data)) == 0
    with connect_db(database, read_only=True) as connection:
        fit, reason = connection.execute("SELECT fit, reason FROM job_scores").fetchone()
    assert fit == expected_fit
    if fit == 3:
        assert ("master's degree" if "master" in degree else "doctorate") in reason
        assert len(requests) == 1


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
