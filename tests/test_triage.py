from dataclasses import replace
from datetime import date, timedelta
import json

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import SCORE_REVISION, connect_db, database_counts, save_discord_feedback, save_jobs
from jobagent.pipeline.normalize import Job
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
    if stage == "work":
        return {
            "track": "da", "work_mode": "remote", "work_alignment": 3,
            "reason": "The posting involves product experimentation.",
        }
    if stage in ("evidence", "scope"):
        count = schema["properties"]["verdicts"]["minItems"]
        return {"verdicts": [{"supported": True, "reason": "The cited example supports the requirement."}] * count}
    criteria = schema["$defs"]["RequirementAssessment"]["properties"]["requirement"]["enum"]
    count = schema["properties"]["checks"]["minItems"]
    return {"checks": [
        {
            "requirement": index, "resume_id": "example-exp-01",
            "material_gap": None if match == "supported" else "The scope of experimentation is unclear.",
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

    assert main(_args(database, sample_data)) == 0
    assert "queued 20, saved 20 scores, failed 0" in capsys.readouterr().out
    assert database_counts(database)["job_scores"] == 20
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("SELECT DISTINCT model, track, fit, work_alignment FROM job_scores").fetchall() == [
            ("fixture-local", "da", 4, 3)
        ]
    assert main(_args(database, sample_data)) == 0
    assert "queued 0" in capsys.readouterr().out
    assert len(requests) == 80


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
            INSERT INTO picks (job_id, pick_date, track, rank, discord_message_id) VALUES (?, ?, 'mle', ?, ?)
        """, [(1, today, 3, "101"), (2, today, 1, None), (3, today, 2, None), (5, yesterday, 1, "105")])

    assert _select(database, sample_data, capsys)["picks"] == []
    _mock_local_model(monkeypatch)
    assert main(_args(database, sample_data)) == 0
    assert "queued 4, saved 4 scores, failed 0" in capsys.readouterr().out
    picks = _select(database, sample_data, capsys)["picks"]
    assert [pick["rank"] for pick in picks] == [1, 2]
    assert {pick["job_id"] for pick in picks} == {1, 4}
    assert all(pick["track"] == "da" and pick["fit"] == 4 and "Old evidence" not in pick["reason"] for pick in picks)

    with connect_db(database, read_only=True) as connection:
        assert connection.execute(
            "SELECT job_id, fit FROM job_scores WHERE score_revision = ? ORDER BY job_id", (SCORE_REVISION,),
        ).fetchall() == [(1, 4), (2, 2), (3, 2), (4, 4)]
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
            INSERT INTO picks (job_id, pick_date, track, rank, discord_message_id) VALUES (1, ?, 'da', 1, '101')
        """, (today,))
        connection.execute("""
            INSERT INTO job_scores (job_id, model, track, work_alignment, fit, reason, evidence)
            VALUES (1, 'fixture-local', 'da', 5, 4, 'Old evidence.', '[]')
        """)

    def answer(stage, schema, _):
        if stage == "work":
            assert save_discord_feedback(
                database, message_id="101", interaction_id="202", action="later",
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
    assert scores == [(1, 4), (2, 3), (3, 3)]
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
        assert connection.execute("SELECT fit FROM job_scores").fetchall() == [(3,)]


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
    posting = replace(Job(**postings[0]), location="New York, NY (Onsite)")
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
                resume_id=None, material_gap="The candidate spent twenty years leading large-scale systems.",
            )
        return output

    _mock_local_model(monkeypatch, answer)
    assert main(_args(database, sample_data)) == 0
    with connect_db(database, read_only=True) as connection:
        fit, reason, evidence = connection.execute("SELECT fit, reason, evidence FROM job_scores").fetchone()
    assert fit == 3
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
            assert schema["properties"]["verdicts"]["minItems"] == 1
            return {"verdicts": [{"supported": False, "reason": "The cited work lacks engineering evidence."}]}
        return _answer(stage, schema)

    requests = _mock_local_model(monkeypatch, answer)
    assert main(_args(database, sample_data)) == 0
    assert [request["stage"] for request in requests][-1] == reject_at
    with connect_db(database, read_only=True) as connection:
        fit, reason = connection.execute("SELECT fit, reason FROM job_scores").fetchone()
    assert fit == 2
    assert reason == f"Evidence incomplete for “{requirement}”."


@pytest.mark.parametrize(("requirement", "fit", "years"), [
    ("Minimum qualifications\nHave 8+ years of experimentation experience.", 3, 8),
    ("Minimum qualifications\nHave 5+ years of experimentation experience.", 4, 5),
    ("Preferred experience\nHave 8+ years of experimentation experience.", 4, None),
    ("8+ years of experimentation experience or equivalent qualifications.", 4, None),
])
def test_explicit_experience_minimum_caps_fit(database, postings, sample_data, monkeypatch, requirement, fit, years):
    posting = Job(**postings[0])
    save_jobs(database, [replace(posting, raw_text=f"{posting.raw_text}\n{requirement}")])
    _mock_local_model(monkeypatch)

    assert main(_args(database, sample_data)) == 0
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("SELECT fit, years_required FROM job_scores").fetchone() == (fit, years)


@pytest.mark.parametrize(("section", "degree", "expected_fit"), [
    ("Qualifications", "A PhD in behavioral economics, or a related field.", 2),
    ("Preferred qualifications", "A PhD in behavioral economics.", 4),
    ("Qualifications", "A PhD in behavioral economics or equivalent experience.", 4),
    ("Qualifications", "A PhD or master's degree in behavioral economics.", 4),
])
def test_unambiguous_required_doctorate_caps_fit(
    database, postings, sample_data, monkeypatch, section, degree, expected_fit,
):
    posting = Job(**postings[0])
    save_jobs(database, [replace(posting, raw_text=f"{posting.raw_text}\n{section}\n{degree}")])
    requests = _mock_local_model(monkeypatch)

    assert main(_args(database, sample_data)) == 0
    with connect_db(database, read_only=True) as connection:
        fit, reason = connection.execute("SELECT fit, reason FROM job_scores").fetchone()
    assert fit == expected_fit
    if fit == 2:
        assert "doctorate" in reason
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
