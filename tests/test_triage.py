from dataclasses import replace
import json

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import connect_db, database_counts, save_jobs
from jobagent.pipeline.normalize import Job
from jobagent.providers.local import LocalModel, LocalModelError, local_base_url


def _mock_local_model(monkeypatch, answer):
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
        track, other = schema["schema"]["anyOf"]
        assert track["properties"]["track"]["enum"] == ["da"]
        assert "example-exp-01" in track["properties"]["profile_evidence"]["items"]["enum"]
        assert "Design controlled experiments and analyze activation funnels." in (
            track["properties"]["evidence"]["items"]["enum"]
        )
        assert other["properties"]["fit"]["maximum"] == 3
        assert track["properties"]["work_alignment"]["maximum"] == 5
        assert "example-exp-01" in payload["messages"][-1]["content"]
        assert "Work on product experiments or evaluation of machine learning systems." in payload["messages"][-1]["content"]
        requests.append(payload)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer(requests))}}]})

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr("jobagent.pipeline.triage.httpx.Client", client)
    return requests


def _score(evidence):
    return {
        "track": "da",
        "years_required": None,
        "work_mode": "remote",
        "qualification_fit": "direct",
        "work_alignment": 3,
        "fit": 4,
        "reason": "Product experimentation matches the profile.",
        "evidence": [evidence],
        "profile_evidence": ["example-exp-01"],
        "flags": [],
    }


def _args(database, sample_data):
    return [
        "--data-dir", str(database.parent), "triage",
        "--config", str(sample_data.parent / "config.yaml"),
        "--profile", str(sample_data / "master_resume.yaml"),
    ]


def test_twenty_fixture_postings_save_valid_scores(database, postings, sample_data, monkeypatch, capsys):
    posting = Job(**postings[0])
    assert save_jobs(database, [
        replace(posting, url=f"https://example.com/jobs/{i}", dedupe_key=f"fixture-{i}")
        for i in range(20)
    ]) == 20
    requests = _mock_local_model(monkeypatch, lambda _: _score(posting.raw_text))

    assert main(_args(database, sample_data)) == 0
    assert "queued 20, saved 20 scores, failed 0" in capsys.readouterr().out
    assert database_counts(database)["job_scores"] == 20
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("SELECT DISTINCT model, track, fit, work_alignment FROM job_scores").fetchall() == [
            ("fixture-local", "da", 4, 3)
        ]
    assert main(_args(database, sample_data)) == 0
    assert "queued 0" in capsys.readouterr().out
    assert len(requests) == 20


def test_triage_reads_the_complete_profile_and_posting(database, postings, sample_data, monkeypatch):
    posting = Job(**postings[0])
    intro = "The role partners with the product team."
    late_requirement = "Experience with retail demand forecasting."
    description = f"{intro}\nResponsibilities\n{posting.raw_text}\n" + ("Supporting detail. " * 350)
    save_jobs(database, [replace(posting, raw_text=f"{description}\n{late_requirement}")])

    profile = json.loads((sample_data / "master_resume.yaml").read_text())
    late_fact = " ".join(["Designed an evaluation process for the forecasting model."] * 5)
    profile["bullets"].extend(
        {"id": f"fixture-entry-{index}", "text": late_fact}
        for index in range(9)
    )
    profile_path = database.parent / "profile.yaml"
    profile_path.write_text(json.dumps(profile))
    output = _score(posting.raw_text)
    output["profile_evidence"] = ["fixture-entry-8"]
    requests = _mock_local_model(monkeypatch, lambda _: output)

    assert main([*_args(database, sample_data), "--profile", str(profile_path)]) == 0
    payload, = requests
    prompt = payload["messages"][-1]["content"]
    assert f'"fixture-entry-8": "{late_fact}"' in prompt
    assert intro in prompt and late_requirement in prompt
    assert database_counts(database)["job_scores"] == 1


def test_rescore_refreshes_only_eligible_unshown_postings(database, postings, sample_data, monkeypatch, capsys):
    posting = Job(**postings[0])
    save_jobs(database, [
        replace(posting, url=f"https://example.com/{index}", dedupe_key=f"fixture-{index}")
        for index in range(3)
    ])
    output = _score(posting.raw_text)
    output["fit"] = 3
    requests = _mock_local_model(monkeypatch, lambda _: output)
    args = _args(database, sample_data)
    assert main(args) == 0
    assert main(args) == 0
    assert len(requests) == 3

    with connect_db(database) as connection:
        connection.execute("INSERT INTO picks (job_id, pick_date, track, rank) VALUES (2, '2026-12-09', 'da', 1)")
        connection.execute("INSERT INTO feedback (job_id, action) VALUES (3, 'skip')")
    output["fit"] = 4
    assert main([*args, "--rescore"]) == 0
    assert "queued 1, saved 1 scores, failed 0" in capsys.readouterr().out
    assert len(requests) == 4
    with connect_db(database, read_only=True) as connection:
        scores = connection.execute("SELECT job_id, fit FROM job_scores ORDER BY job_id").fetchall()
    assert scores == [(1, 4), (2, 3), (3, 3)]
    assert database_counts(database)["picks"] == database_counts(database)["feedback"] == 1


def test_rescore_does_not_replace_a_score_selected_during_inference(database, postings, sample_data, monkeypatch):
    posting = Job(**postings[0])
    save_jobs(database, [posting])
    output = _score(posting.raw_text)

    def answer(calls):
        if len(calls) == 1:
            return {**output, "fit": 3}
        with connect_db(database) as connection:
            connection.execute("INSERT INTO picks (job_id, pick_date, track, rank) VALUES (1, '2026-12-09', 'da', 1)")
        return output

    _mock_local_model(monkeypatch, answer)
    args = _args(database, sample_data)
    assert main(args) == 0
    assert main([*args, "--rescore"]) == 0
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("SELECT fit FROM job_scores").fetchall() == [(3,)]


def test_invented_quote_is_rejected_then_retried(database, postings, sample_data, monkeypatch):
    posting = Job(**postings[0])
    save_jobs(database, [posting])
    requests = _mock_local_model(
        monkeypatch,
        lambda calls: _score("An invented requirement") if len(calls) == 1 else _score(posting.raw_text),
    )

    assert main(_args(database, sample_data)) == 0
    assert len(requests) == 2
    with connect_db(database, read_only=True) as connection:
        evidence, = connection.execute("SELECT evidence FROM job_scores").fetchone()
        assert json.loads(evidence) == [posting.raw_text]
    trace_path, = (database.parent / "traces").glob("*.jsonl")
    failed, accepted = [json.loads(line) for line in trace_path.read_text().splitlines()]
    assert failed["attempt"] == 1 and "missing from" in failed["error"]
    assert accepted["attempt"] == 2 and accepted["error"] is None


@pytest.mark.parametrize("invalid", ["wrong-resume-id", "missing-resume-id", "disallowed-track", "invalid-fit"])
def test_invalid_score_is_never_saved(invalid, database, postings, sample_data, monkeypatch):
    posting = Job(**postings[0])
    save_jobs(database, [posting])
    output = _score(posting.raw_text)
    if invalid == "wrong-resume-id":
        output["profile_evidence"] = ["invented-project"]
    elif invalid == "missing-resume-id":
        output["profile_evidence"] = []
    elif invalid == "disallowed-track":
        output["track"] = "mle"
    else:
        output["fit"] = "4"
    requests = _mock_local_model(monkeypatch, lambda _: output)

    assert main(_args(database, sample_data)) == 1
    assert len(requests) == 2
    assert database_counts(database)["job_scores"] == 0


def test_location_filter_precedes_any_model_call(database, postings, sample_data, monkeypatch):
    posting = replace(Job(**postings[0]), location="New York, NY (Onsite)")
    save_jobs(database, [posting])
    requests = _mock_local_model(monkeypatch, lambda _: _score(posting.raw_text))

    assert main(_args(database, sample_data)) == 0
    assert requests == []
    assert database_counts(database)["job_scores"] == 0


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


def test_transferable_score_uses_only_known_resume_facts(database, postings, sample_data, monkeypatch):
    posting = Job(**postings[0])
    save_jobs(database, [posting])
    output = _score(posting.raw_text)
    output.update(
        fit=5, qualification_fit="transferable",
        reason="The candidate spent twenty years leading large-scale systems.",
        evidence=[posting.raw_text, posting.raw_text],
    )
    _mock_local_model(monkeypatch, lambda _: output)

    assert main(_args(database, sample_data)) == 0
    with connect_db(database, read_only=True) as connection:
        fit, reason, evidence = connection.execute("SELECT fit, reason, evidence FROM job_scores").fetchone()
    assert fit == 3
    assert reason.startswith("Transferable experience. Designed product experiments")
    assert "twenty years" not in reason
    assert json.loads(evidence) == [posting.raw_text]


def test_boilerplate_is_rejected_even_if_it_appears_in_posting(database, postings, sample_data, monkeypatch):
    boilerplate = "At the company, we are committed to fostering a diverse and inclusive workplace."
    posting = replace(Job(**postings[0]), raw_text=f"{postings[0]['raw_text']}\n{boilerplate}")
    save_jobs(database, [posting])
    requests = _mock_local_model(
        monkeypatch, lambda calls: _score(boilerplate if len(calls) == 1 else postings[0]["raw_text"]),
    )

    assert main(_args(database, sample_data)) == 0
    assert len(requests) == 2
    with connect_db(database, read_only=True) as connection:
        evidence, = connection.execute("SELECT evidence FROM job_scores").fetchone()
    assert json.loads(evidence) == [postings[0]["raw_text"]]


@pytest.mark.parametrize(("requirement", "fit", "years"), [
    ("Minimum qualifications\nHave 8+ years of experimentation experience.", 3, 8),
    ("Minimum qualifications\nHave 5+ years of experimentation experience.", 4, 5),
    ("Preferred experience\nHave 8+ years of experimentation experience.", 4, None),
    ("8+ years of experimentation experience or equivalent qualifications.", 4, None),
])
def test_explicit_experience_minimum_caps_fit(database, postings, sample_data, monkeypatch, requirement, fit, years):
    posting = Job(**postings[0])
    save_jobs(database, [replace(posting, raw_text=f"{posting.raw_text}\n{requirement}")])
    _mock_local_model(monkeypatch, lambda _: _score(posting.raw_text))

    assert main(_args(database, sample_data)) == 0
    with connect_db(database, read_only=True) as connection:
        assert connection.execute("SELECT fit, years_required FROM job_scores").fetchone() == (fit, years)


@pytest.mark.parametrize("url", [
    "https://example.com/v1",
    "http://localhost.example.com/v1",
    "http://localhost@example.com/v1",
    "http://user@localhost/v1",
])
def test_resume_profile_cannot_be_sent_to_nonlocal_endpoints(url):
    with pytest.raises(ValueError, match="local HTTP"):
        local_base_url(url)
