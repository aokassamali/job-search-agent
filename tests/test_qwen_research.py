"""Frozen Qwen behavior for offline comparison only."""
from dataclasses import replace
import json
import httpx
import pytest
from jobagent.db import database_counts, save_jobs
from jobagent.pipeline.filters import filter_database, load_filter_policy
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.qwen_research import _score_job
from jobagent.pipeline.triage import _read_rubric, load_profile
from jobagent.providers.local import LocalModel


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

    monkeypatch.setattr("httpx.Client", client)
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


def replay(database, sample_data, path=None):
    policy = load_filter_policy(sample_data.parent / "config.yaml")
    decision, = filter_database(database, policy)
    profile = load_profile(path or sample_data / "master_resume.yaml")
    rubrics = {t.name: _read_rubric(t, database.parent) for t in policy.tracks}
    with httpx.Client(trust_env=False, follow_redirects=False) as client:
        model = LocalModel.connect(client, "http://127.0.0.1:8080/v1", None)
        return _score_job(model, decision, profile, rubrics)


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

    assert replay(database, sample_data, profile_path)[0]
    work, review, _, _ = requests
    assert "Work on product experiments or evaluation of machine learning systems." in work["messages"][-1]["content"]
    assert "example-exp-01" not in work["messages"][-1]["content"]
    prompt = review["messages"][-1]["content"]
    assert f'"fixture-entry-8": "{late_fact}"' in prompt
    assert intro in prompt and late_requirement in prompt
    assert database_counts(database)["job_scores"] == 0


def test_invented_criterion_is_rejected_then_retried(database, postings, sample_data, monkeypatch):
    posting = Job(**postings[0])
    save_jobs(database, [posting])

    def answer(stage, schema, calls):
        output = _answer(stage, schema)
        if stage == "qualifications" and len(calls) == 2:
            output["checks"][0]["requirement"] = 100
        return output

    requests = _mock_local_model(monkeypatch, answer)
    result, traces = replay(database, sample_data)
    assert len(requests) == 5
    reason, evidence = result["reason"], result["evidence"]
    assert posting.raw_text in reason
    assert "Designed product experiments" in reason
    assert evidence == [posting.raw_text]
    work, failed, accepted, verified, scoped = traces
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
    result, traces = replay(database, sample_data)
    assert [r["stage"] for r in requests] == ["work", "qualifications", "qualifications"]
    assert result["fit"] < 8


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
    assert replay(database, sample_data)[0] is None
    assert len(requests) == (2 if invalid == "disallowed-track" else 3)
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
    result, traces = replay(database, sample_data)
    fit, reason, evidence = result["fit"], result["reason"], result["evidence"]
    assert fit == 6
    assert missing in reason
    assert "twenty years" not in reason
    assert evidence == [core, missing]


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
    result, traces = replay(database, sample_data)
    assert [request["stage"] for request in requests][-1] == reject_at
    fit, reason = result["fit"], result["reason"]
    assert fit == 2
    assert f"Evidence incomplete for “{requirement}”." in reason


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
    result, traces = replay(database, sample_data, path)
    years, score, reason = result["years_required"], result["fit"], result["reason"]
    quotes, flags = result["evidence"], result["flags"]
    assert (years, score) == (minimum, fit)
    if fit < 8:
        assert required == quotes[0]
        assert f"at least {minimum} years" in reason
        assert ("tenure unverified" if profile_years is None else f"lists {profile_years:g} year") in reason
        assert any(f"at least {minimum} years" in gap for gap in flags)


def test_recommendation_cites_substantive_work_instead_of_using_a_bullet_as_proof_of_tenure(
    database, postings, sample_data, monkeypatch,
):
    posting = Job(**postings[0])
    task = "Design controlled product experiments."
    text = f"{posting.raw_text}\nQualifications\n4 years of relevant experience.\n{task}"
    save_jobs(database, [replace(posting, raw_text=text)])
    _mock_local_model(monkeypatch)
    result, traces = replay(database, sample_data)
    fit, reason = result["fit"], result["reason"]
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
    result, traces = replay(database, sample_data)
    alignment, fit, reason = result["work_alignment"], result["fit"], result["reason"]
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

    result, traces = replay(database, sample_data)
    fit, reason = result["fit"], result["reason"]
    assert fit == expected_fit
    if fit == 3:
        assert ("master's degree" if "master" in degree else "doctorate") in reason
        assert len(requests) == 1


@pytest.mark.parametrize("line,label", [
    ("Mentor junior engineers through code reviews.", "code reviews"),
    ("Operate data ingestion pipelines.", "maintained pipelines"),
    ("Build and maintain data models, pipelines, targeting logic and automated workflows.", "maintained pipelines"),
    ("Conduct design and code reviews and help engineering teams make architecture decisions.", "code reviews"),
    ("Own customer retention metrics.", "metrics ownership"),
    ("Experience deploying models to production and monitoring them after launch.", "production model ownership"),
])
def test_missing_real_ownership_caps_even_an_optimistic_review(database, postings, sample_data, monkeypatch, line, label):
    body = "Responsibilities\nDesign product experiments.\n" + line
    save_jobs(database, [replace(Job(**postings[0]), raw_text=body)])
    calls = _mock_local_model(monkeypatch)
    result, _ = replay(database, sample_data)
    assert [c["stage"] for c in calls] == ["work", "qualifications"]
    fit, reason, assessment = result["fit"], result["reason"], result["assessment"]
    assert fit <= 7 and label in reason and "ownership" in assessment["components"]["limits"]
    assert any(c["requirement"] == line and c.get("gap") == "ownership" for c in assessment["checks"])
