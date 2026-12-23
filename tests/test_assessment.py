"""Independent local work and résumé reviews. No subscription or live model calls."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import date
import json

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import (
    SCHEMA_VERSION, SCORE_REVISION, connect_db, database_counts, initialize_db, read_stored_jobs,
    save_job_score, save_jobs,
)
from jobagent.pipeline import audit
from jobagent.pipeline.descriptions import experience_minimum
from jobagent.pipeline.matching import EvidenceIndex, Requirements, fact_excerpt
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.qualifications import CRITERIA_VERSION, gap_category, needs_criteria_review
from jobagent.pipeline.triage import triage_database
from jobagent.providers.local import LocalModel, OutputLimit, THINKING_TOKENS
from test_triage import _answer, _mock_local_model


@pytest.mark.parametrize("noise", [
    "Originally posted on ExampleJobs",
    "Successful completion of interview required to meet job qualification",
    "Candidates should be aware that this team serves critical infrastructure; shortlisted candidates "
    "would therefore be subject to heightened security checks. All personal data will be handled privately.",
    "Ensure you have all necessary documents available when starting the application process.",
    "Prior to submitting your application, check your profile.",
    "Heavy modeling experience is not required: we value continuous learning.",
])
def test_non_qualifications_never_reach_selected_or_remaining_checks(noise):
    work = "Conduct interviews with customers and analyze their feedback."
    skill = "Maintain active security clearance."
    plan = Requirements.extract(f"Responsibilities\n{work}\nRequirements\n{noise}\n{skill}")
    assert plan.required == [skill] and plan.duties == work
    assert set(plan.choices.values()) | set(plan.remaining) == {work, skill}


def test_mixed_paragraph_preserves_real_requirements_and_alternatives():
    line = "Minimum of 3 years of experience in reporting, preferably in retail."
    body = ("Qualifications\nCandidates must complete an interview. Active CPA required.\n"
            "An MBA is not required, but knowledge of Python is required.\n"
            f"{line}\nDesired characteristics\n8 years of experience in retail.")
    assert experience_minimum(body) == 3
    assert Requirements.extract(body).required == ["Active CPA required.", "knowledge of Python is required.", line]
    assert gap_category("credential", "Experience with cloud or equivalent platforms.") == "tool"
    assert gap_category("credential", "Degree or equivalent experience.") == "scope"
    assert gap_category("credential", "Required certification in cloud platforms.") == "credential"


def test_only_affected_unshown_rows_reenter_normal_queue_once(database, sample_data, postings, monkeypatch):
    post = Job(**postings[0])
    credit = "Originally posted on ExampleJobs"
    assert save_jobs(database, [
        replace(post, title=f"Product Analyst {i}", url=f"https://example.test/{i}", dedupe_key=f"job-{i}",
                raw_text=post.raw_text + "\n" + credit)
        for i in range(1, 7)
    ]) == 6
    for i in range(1, 7):
        check = {"requirement": credit, "gap": "other", "support": "missing", "type": "duty"}
        if i == 2:
            check.update(requirement="Maintain a distributed data pipeline.", gap="scope")
        assessment = {"checks": [check]}
        if i == 6:
            assessment["criteria_version"] = CRITERIA_VERSION
        assert save_job_score(database, i, "fixture-local", {
            "fit": 6, "track": "da", "work_alignment": 7, "years_required": None, "work_mode": "remote",
            "reason": "Old assessment", "evidence": [], "flags": [], "assessment": assessment,
        })
    with connect_db(database) as conn:
        conn.execute("INSERT INTO feedback (job_id, action) VALUES (3, 'skip'), (4, 'applied')")
        conn.execute("INSERT INTO picks (job_id, pick_date, track, rank, score_revision) "
                     "VALUES (5, '2026-01-03', 'da', 1, ?)", (SCORE_REVISION,))
    assert [j.id for j in read_stored_jobs(database) if j.recheck] == [1]
    calls = _mock_local_model(monkeypatch)
    args = database, sample_data.parent / "config.yaml", sample_data / "master_resume.yaml"
    run = triage_database(*args, all_eligible=True)
    assert run.scored == run.queued == 1
    assert [r["stage"] for r in calls] == ["work", "qualifications", "evidence", "scope"]
    assert triage_database(*args, all_eligible=True).queued == 0
    with connect_db(database, read_only=True) as conn:
        assert conn.execute("SELECT fit FROM job_scores ORDER BY job_id").fetchall() == [(8,)] + [(6,)] * 5
    assert needs_criteria_review({"checks": [{"gap": "ownership", "requirement": "Define metrics."}]})
    assert not needs_criteria_review({"checks": [{"gap": "ownership", "requirement": "Own metrics."}]})


def test_show_job_only_reads_stored_posting(database, postings, capsys):
    job = replace(Job(**postings[0]), raw_text="Opening line\n\x1b[1m" + "x" * 2000 + "\nLast line")
    save_jobs(database, [job])
    before = database.read_bytes()
    assert main(["--data-dir", str(database.parent), "show-job", "1", "1", "99"]) == 1
    result = capsys.readouterr()
    assert result.out.count(job.url) == 1 and "Opening line" in result.out and "Last line" in result.out
    assert "\x1b" not in result.out and "#99" in result.err and database.read_bytes() == before


def test_retrieval_prefers_relevant_accomplishments_and_can_abstain():
    facts = {
        "first": "Built a fundraising forecast for a seed round.",
        "research": "Conducted A/B tests with digital asset traders. Estimated treatment effects.",
        "model": "Used integer programming to allocate scarce inventory.",
        "tools": "Maintained ETL jobs for aggregated reports.",
    }
    index = EvidenceIndex(facts)
    assert list(index.retrieve("Design experiments and causal analyses in crypto.")) == ["research"]
    assert list(index.retrieve("Optimization and operations research")) == ["model"]
    assert list(index.retrieve("Build data pipelines")) == ["tools"]
    assert not index.retrieve("Professional licensing in nursing")
    assert not EvidenceIndex({}).retrieve("SQL")
    entry = "EXPERIENCE Company | Employee Jul 2020 – Dec 2021 " + facts["research"]
    excerpt = fact_excerpt(entry, "Measure causal impact.")
    assert excerpt == "Estimated treatment effects." and excerpt in entry


def test_requirements_are_selected_before_seeing_any_resume():
    requirements = "\n".join(
        ["Proactive self-starter with strong communication skills.",
         "A positive attitude and ability to collaborate.",
         "Able to work without constant supervision.",
         "You are comfortable operating in ambiguous environments.",
         "You build strong relationships across the organization.",
         "You are passionate about high quality customer experiences.",
         "3+ years of relevant work experience in analytics."]
    )
    duty = "Design controlled experiments and analyze activation funnels."
    plan = Requirements.extract(f"Responsibilities\n{duty}\nRequired qualifications\n{requirements}")
    assert duty in plan.choices.values()
    assert any("3+ years" in s for s in plan.choices.values())
    assert len(plan.choices) <= 6
    assert set(plan.required) <= set(plan.choices.values()) | set(plan.remaining)


def test_inputs_are_independent_and_displayed_claims_are_grounded(database, postings, sample_data, monkeypatch):
    posting = Job(**postings[0])
    save_jobs(database, [posting])
    profile_path = database.parent / "profile.json"
    profile = json.loads((sample_data / "master_resume.yaml").read_text())
    profile["goals"] = ["Unique goal marker for experiments."]
    profile["bullets"] = [
        {"id": "fundraising", "text": "Supported a funding round with a forecast."},
        *profile["bullets"],
        {"id": "other", "text": "Volunteered at the community center."},
    ]
    profile_path.write_text(json.dumps(profile))
    made_up = "Owned decisions without check-ins."

    def answer(stage, schema, requests):
        result = _answer(stage, schema)
        if stage == "work":
            result["reason"] = "A fictitious responsibility."
        elif stage == "scope":
            result["verdicts"][0]["reason"] = made_up
        return result

    requests = _mock_local_model(monkeypatch, answer)
    result = triage_database(database, sample_data.parent / "config.yaml", profile_path)
    assert (result.scored, result.calls) == (1, 4)
    work, qualifications, *reviews = [request["messages"][-1]["content"] for request in requests]
    assert "Unique goal marker" in work and "fundraising" not in work and "Designed product" not in work
    assert all("Unique goal marker" not in text for text in [qualifications, *reviews])
    assert posting.raw_text in qualifications
    assert all(bullet["text"] in qualifications for bullet in profile["bullets"])
    hints = json.loads(qualifications.split("Suggested IDs by criterion\n")[1].splitlines()[0])
    assert hints["1"][0] == "example-exp-01"
    with connect_db(database, read_only=True) as conn:
        reason, raw = conn.execute("SELECT reason,assessment FROM job_scores").fetchone()
    assessment = json.loads(raw)
    assert made_up not in reason and "fictitious" not in reason
    assert assessment["work_reason"] in posting.raw_text
    assert profile["bullets"][1]["text"] in assessment["fit_reason"]
    assert assessment["checks"] == [{
        "requirement": posting.raw_text, "type": "duty", "support": "meets",
        "ids": ["example-exp-01"], "retrieved": hints["1"],
    }]


@pytest.mark.parametrize(("failure", "cached", "retry"), [
    ("qualifications", "work", ["qualifications", "evidence", "scope"]),
    ("scope", "work", ["qualifications", "evidence", "scope"]),
    ("work", "fit", ["work"]),
])
def test_failed_half_cannot_be_selected_and_only_failed_half_retries(
    database, postings, sample_data, monkeypatch, failure, cached, retry,
):
    save_jobs(database, [Job(**postings[0])])
    fail = True

    def answer(stage, schema, requests):
        if fail and stage == failure:
            with connect_db(database, read_only=True) as conn:
                saved = conn.execute("SELECT phase FROM triage_checkpoints").fetchall()
            assert saved == ([] if failure == "work" else [("work",)])
            return {}
        return _answer(stage, schema)

    requests = _mock_local_model(monkeypatch, answer)
    args = database, sample_data.parent / "config.yaml", sample_data / "master_resume.yaml"
    first = triage_database(*args)
    assert first.failed and first.scored == 0
    assert database_counts(database)["job_scores"] == database_counts(database)["picks"] == 0
    with connect_db(database) as conn:
        assert conn.execute("SELECT phase FROM triage_checkpoints").fetchall() == [(cached,)]
    requests.clear()
    fail = False
    second = triage_database(*args)
    assert (second.scored, second.calls) == (1, len(retry))
    assert [r["stage"] for r in requests] == retry
    with connect_db(database) as conn:
        assert conn.execute("SELECT work_alignment,fit FROM job_scores").fetchall() == [(7, 8)]
        assert not conn.execute("SELECT * FROM triage_checkpoints").fetchall()


@pytest.mark.parametrize(("change", "reuse_work"), [
    ("goals", False), ("posting", False), ("rescore", False), ("facts", True),
])
def test_checkpoint_reuse_depends_only_on_its_inputs(
    database, postings, sample_data, monkeypatch, change, reuse_work,
):
    save_jobs(database, [Job(**postings[0])])
    path = database.parent / "fixture.yaml"
    profile = json.loads((sample_data / "master_resume.yaml").read_text())
    path.write_text(json.dumps(profile))
    fail = True

    def answer(stage, schema, requests):
        return {} if fail and stage == "qualifications" else _answer(stage, schema)

    requests = _mock_local_model(monkeypatch, answer)
    args = database, sample_data.parent / "config.yaml", path
    assert triage_database(*args).failed
    fail = False
    requests.clear()
    if change == "goals":
        profile["goals"] = ["A revised goal."]
    elif change == "posting":
        with connect_db(database) as conn:
            conn.execute("UPDATE jobs SET raw_text=raw_text || ' Measure conversion rates.'")
    elif change == "facts":
        profile["bullets"][0]["text"] += " Updated evidence."
    path.write_text(json.dumps(profile))
    assert triage_database(*args, rescore=change == "rescore").scored == 1
    assert ("work" not in [r["stage"] for r in requests]) == reuse_work


def test_replay_reports_partial_diagnosis_without_saving(database, postings, sample_data, monkeypatch):
    base = replace(Job(**postings[0]), posted_at="2026-12-10")
    save_jobs(database, [base, replace(base, title="Data Analyst", dedupe_key="two", url="https://fixture.test/2")])
    with connect_db(database) as conn:
        conn.executemany("INSERT INTO picks(job_id,pick_date,track,rank) VALUES (?,'2026-12-11','da',?)",
                         [(1, 1), (2, 2)])
    monkeypatch.setattr(audit, "model_server", lambda *a, **kw: nullcontext())

    def answer(stage, schema, requests):
        value = _answer(stage, schema)
        if stage == "qualifications":
            value["checks"][0]["resume_id"] = None
        return value

    requests = _mock_local_model(monkeypatch, answer)
    before = database.read_bytes()
    args = database, sample_data.parent / "config.yaml", date(2026, 12, 11), sample_data / "master_resume.yaml"
    item, = audit.audit_picks(*args, replay=True, details=True, job_id=2)
    assert item["replay"]["work_alignment"] == 7 and item["replay"]["fit"] is None
    assert item["failed_stage"] == "qualifications" and "material gap" in item["replay_error"]
    assert item["model_calls"] == len(requests) == 3
    assert item["stages"][-1]["failure_kind"] == "validation"
    public, = audit.audit_summary([item])
    assert public["job_id"] == 2 and public["replay"]["failed_stage"] == "qualifications"
    assert "resume_id" not in json.dumps(public) and base.raw_text not in json.dumps(public)
    assert database.read_bytes() == before and not (database.parent / "traces").exists()
    with pytest.raises(ValueError, match="not in the saved digest"):
        audit.audit_picks(*args, job_id=555)


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_reasoning_is_never_returned_or_saved_and_limits_are_explicit(finish):
    def response(request):
        body = json.loads(request.content)
        assert body["reasoning_effort"] == "low" and body["chat_template_kwargs"]["enable_thinking"]
        assert body["max_tokens"] == 100 + THINKING_TOKENS
        return httpx.Response(200, json={
            "choices": [{"message": {"reasoning_content": "private scratch",
                                     "content": '<think>private scratch</think>{"value":1}'},
                         "finish_reason": finish}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 123},
        })

    metrics = {}
    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        model = LocalModel(client, "http://127.0.0.1:8080/v1", "fixture", reasoning=True)
        if finish == "length":
            with pytest.raises(OutputLimit, match="output limit"):
                model.complete("prompt", {}, max_tokens=100, metrics=metrics)
        else:
            assert model.complete("prompt", {}, max_tokens=100, metrics=metrics) == '{"value":1}'
    assert metrics["reasoning_observed"] and metrics["finish_reason"] == finish
    assert (metrics["prompt_tokens"], metrics["completion_tokens"]) == (500, 123)
    assert "private scratch" not in json.dumps(metrics)


def test_upgrade_from_schema_13_preserves_existing_scores(database, postings):
    save_jobs(database, [Job(**postings[0])])
    with connect_db(database) as conn:
        conn.execute("DROP TABLE triage_checkpoints")
        conn.execute("ALTER TABLE job_scores DROP COLUMN assessment")
        conn.execute("ALTER TABLE shortlist_reviews DROP COLUMN verify_ids")
        conn.execute("""
            INSERT INTO job_scores(job_id, model, track, fit, work_alignment, score_revision, reason, evidence)
            VALUES(1,'previous','da',8,7,4,'Stored reason','[]')
        """)
        conn.execute("PRAGMA user_version=13")
    initialize_db(database)
    with connect_db(database) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert conn.execute("SELECT score_revision,fit,assessment FROM job_scores").fetchone() == (4, 8, "{}")
        assert not conn.execute("SELECT * FROM triage_checkpoints").fetchall()
        assert not conn.execute("SELECT verify_ids FROM shortlist_reviews").fetchall()


def test_generation_cutoff_defers_only_that_job_and_retains_work(
    database, postings, sample_data, monkeypatch,
):
    save_jobs(database, [Job(**postings[0])])
    requests = _mock_local_model(monkeypatch)
    complete = LocalModel.complete

    def cutoff(model, prompt, schema, **kwargs):
        if "checks" in schema["properties"]:
            raise OutputLimit("Test completion hit its output limit.")
        return complete(model, prompt, schema, **kwargs)

    monkeypatch.setattr(LocalModel, "complete", cutoff)
    deferred = {}
    args = database, sample_data.parent / "config.yaml", sample_data / "master_resume.yaml"
    result = triage_database(*args, report_deferred=deferred.__setitem__)
    assert deferred == {1: "qualifications output_limit"}
    assert result.calls == 2 and not result.failed and not result.scored
    monkeypatch.setattr(LocalModel, "complete", complete)
    assert triage_database(*args).calls == 3
    assert [q["stage"] for q in requests] == ["work", "qualifications", "evidence", "scope"]


def test_fit_checkpoint_invalidates_when_resume_changes(
    database, postings, sample_data, monkeypatch,
):
    save_jobs(database, [Job(**postings[0])])
    profile_path = database.parent / "profile.yaml"
    profile = json.loads((sample_data / "master_resume.yaml").read_text())
    profile_path.write_text(json.dumps(profile))
    fail = True

    def answer(stage, schema, requests):
        return {} if fail and stage == "work" else _answer(stage, schema)

    requests = _mock_local_model(monkeypatch, answer)
    args = database, sample_data.parent / "config.yaml", profile_path
    assert triage_database(*args).failed
    fail = False
    requests.clear()
    profile["professional_experience_years"] = 2
    profile_path.write_text(json.dumps(profile))
    assert triage_database(*args).calls == 4
    assert "Professional years across fields: 2" in requests[1]["messages"][-1]["content"]


def test_positive_sentence_in_gap_field_cannot_lower_fit(database, postings, sample_data, monkeypatch):
    """Reasoning mode once put a sentence confirming the skill in the missing-skill field."""
    save_jobs(database, [Job(**postings[0])])

    def answer(stage, schema, calls):
        value = _answer(stage, schema)
        if stage == "qualifications":
            gap = schema["$defs"]["RequirementAssessment"]["properties"]["material_gap"]
            assert {"type": "null"} in gap["anyOf"]
            assert any("scope" in option.get("enum", []) for option in gap["anyOf"])
            if len(calls) == 2:
                value["checks"][0]["material_gap"] = "The required tools are explicitly documented."
        return value

    calls = _mock_local_model(monkeypatch, answer)
    result = triage_database(database, sample_data.parent / "config.yaml", sample_data / "master_resume.yaml")
    assert [r["stage"] for r in calls] == ["work", "qualifications", "qualifications", "evidence", "scope"]
    assert result.invalid == 1 and result.scored == 1
    with connect_db(database, read_only=True) as conn:
        assert conn.execute("SELECT fit FROM job_scores").fetchone() == (8,)


def test_summary_provides_coverage_without_sending_resume_or_listing_text():
    marker = "untrusted-private-content"
    record = {"requirement": marker, "ids": [marker], "retrieved": [marker], "support": "meets"}
    raw = {"job_id": 10, "company": marker, "saved": {"reason": marker}, "comparison": {
        "off": {"replay": {"fit": 8, "reason": marker, "assessment": {"checks": [record] * 2}},
                "stages": [{"stage": "scope", "error": marker}], "replay_traces": [marker]},
        "on": {"failed_stage": "server_start", "replay_error": marker},
    }}
    item, = audit.audit_summary([raw])
    assert marker not in json.dumps(item)
    counts = item["comparison"]["off"]["evidence_counts"]
    assert counts["scope_confirmed"] == counts["most_uses_of_one_primary_fact"] == 2
    assert item["comparison"]["on"]["failed_stage"] == "server_start"


def test_reviews_and_metrics_belong_to_the_right_actor():
    from jobagent.pipeline.qualifications import missing_ownership
    learning = "Continuously growing your skills through code review, pairing, and best-practice guidance"
    division = "An analytics/BI/dashboard job. Our analysts own reporting and metrics. You build models."
    plan = Requirements.extract(f"Responsibilities\n{learning}\n{division}\nQualifications\nExperience with SQL.")
    assert plan.duties == "You build models."
    assert "You build models." in [*plan.choices.values(), *plan.remaining]
    assert plan.required == ["Experience with SQL."]
    assert not missing_ownership([learning, division], [])
    duties = ["Guide code reviews and maintain data pipelines.",
              "Our analysts own reporting and metrics, while you own model quality metrics."]
    gaps = missing_ownership(duties, [])
    assert set(gaps) == {"code reviews", "maintained pipelines", "metrics ownership"}
    assert gaps["metrics ownership"] == "you own model quality metrics."
    assert "code reviews" in missing_ownership(["Conduct code reviews to help others grow their skills."], [])
    assert "code reviews" in missing_ownership(["Grow your skills through mentoring and lead code reviews."], [])
    assert "metrics ownership" in missing_ownership(["Partner with our analysts to own revenue metrics."], [])
    assert not missing_ownership(["You will not own the metrics."], [])


def test_v5_recheck_only_for_unseen_misattributed_scope(database, postings, sample_data, monkeypatch):
    learning = "Grow your engineering skills through pairing and code reviews."
    other = "Our analysts own metrics. You build models."
    lines = [learning, other, "You will own the metrics.", "Guide code reviews.", learning, other, other]
    base = Job(**postings[0])
    save_jobs(database, [
        replace(base, title=f"Product Analyst {i}", raw_text=base.raw_text + "\n" + line,
                url=f"https://example.test/old-{i}", dedupe_key=f"old-{i}") for i, line in enumerate(lines)
    ])
    for i, line in enumerate(lines, 1):
        data = {"criteria_version": 5 if i != 7 else CRITERIA_VERSION,
                "checks": [{"requirement": line, "gap": "ownership", "type": "duty"}],
                "components": {"limits": ["ownership"], "decision": "limited"}}
        assert save_job_score(database, i, "fixture-local", {
            "fit": 7, "track": "da", "work_alignment": 8, "years_required": None, "work_mode": "remote",
            "reason": "Old assessment", "evidence": [], "flags": [], "assessment": data,
        })
    with connect_db(database) as conn:
        conn.execute("INSERT INTO feedback(job_id, action) VALUES(5, 'skip')")
        conn.execute("INSERT INTO stretch_picks VALUES(6, '2026-01-03', 1, NULL, '2026-01-03T16:00:00Z')")
    assert [(j.id, j.review_gaps) for j in read_stored_jobs(database) if j.recheck] == [(1, ()), (2, ())]
    _mock_local_model(monkeypatch)
    args = database, sample_data.parent / "config.yaml", sample_data / "master_resume.yaml"
    result = triage_database(*args, rechecks_only=True)
    assert result.queued == result.scored == 2
    assert triage_database(*args, rechecks_only=True).queued == 0
    with connect_db(database) as conn:
        changes = conn.execute("""SELECT job_id, json_extract(assessment,'$.previous.fit'), fit
            FROM job_scores WHERE json_extract(assessment,'$.previous.fit') IS NOT NULL ORDER BY job_id""").fetchall()
        assert changes == [(1, 7, 8), (2, 7, 8)]
