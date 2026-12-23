"""Independent local work and résumé reviews. No subscription or live model calls."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import date
import json

import httpx
import pytest

from jobagent.cli import main
from jobagent.db import SCHEMA_VERSION, connect_db, initialize_db, save_jobs
from jobagent.pipeline import audit
from jobagent.pipeline.descriptions import experience_minimum
from jobagent.pipeline.matching import EvidenceIndex, Requirements, fact_excerpt
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.qualifications import gap_category
from jobagent.providers.local import LocalModel, OutputLimit, THINKING_TOKENS
from test_qwen_research import _answer, _mock_local_model, replay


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
    result, attempts = replay(database, sample_data, profile_path)
    assert len(attempts) == 4
    work, qualifications, *reviews = [request["messages"][-1]["content"] for request in requests]
    assert "Unique goal marker" in work and "fundraising" not in work and "Designed product" not in work
    assert all("Unique goal marker" not in text for text in [qualifications, *reviews])
    assert posting.raw_text in qualifications
    assert all(bullet["text"] in qualifications for bullet in profile["bullets"])
    hints = json.loads(qualifications.split("Suggested IDs by criterion\n")[1].splitlines()[0])
    assert hints["1"][0] == "example-exp-01"
    reason, assessment = result["reason"], result["assessment"]
    assert made_up not in reason and "fictitious" not in reason
    assert assessment["work_reason"] in posting.raw_text
    assert profile["bullets"][1]["text"] in assessment["fit_reason"]
    assert assessment["checks"] == [{
        "requirement": posting.raw_text, "type": "duty", "support": "meets",
        "ids": ["example-exp-01"], "retrieved": hints["1"],
    }]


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
    result, attempts = replay(database, sample_data)
    assert [r["stage"] for r in calls] == ["work", "qualifications", "qualifications", "evidence", "scope"]
    assert sum(a["invalid_response"] for a in attempts) == 1 and result["fit"] == 8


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


@pytest.mark.parametrize("line", [
    "Lead code reviews for the billing team.",
    "Guide code reviews.",
    "Lead pull request reviews for your team.",
    "Mentor junior engineers through regular code reviews.",
    "Provide technical leadership through design and code reviews.",
    "Use code reviews to raise the team's engineering standards.",
    "Set the quality bar through code review.",
    "Guide engineers in code reviews and coach new staff.",
    "Conduct code reviews for a team of analysts.",
    "Conduct team code reviews.",
    "Conduct design and code reviews and help engineering teams make architecture decisions.",
    "Conduct regular code reviews and advise junior developers on design tradeoffs.",
    "Conduct code reviews to help others improve.",
    "Provide mentoring through code reviews.",
    "Provide guidance to junior engineers through code reviews.",
])
def test_review_leadership_requires_professional_leadership(line):
    from jobagent.pipeline.qualifications import missing_ownership
    facts = [("Used Git and participated in code reviews.", "Employment"),
             ("Led code reviews.", "Independent project")]
    assert missing_ownership([line], facts) == {"code reviews": line}
    assert not missing_ownership([line], [("Led code reviews.", "Employment")])


@pytest.mark.parametrize("line", [
    "Proficiency with Git version control and code review.",
    "Participate in code reviews.",
    "Take part in code reviews of Python models.",
    "Apply engineering practices that include code review and automated tests.",
    "Apply established engineering standards including testing and code reviews.",
    "Review pull requests and write tests.",
    "Review production code with a mentor.",
    "Submit your work for code review.",
    "Have your own code reviewed by the team lead.",
    "Receive mentoring and feedback through peer code reviews.",
    "You will be mentored by senior engineers during code review.",
    "Participate in code reviews led by the technical leadership team.",
    "Take part in code reviews with technical leadership.",
    "Mentor developers on testing and participate in code reviews.",
    "Our team leads code reviews while you test new features.",
    "Develop skills through pairing and code reviews.",
    "Lead analysis of sales trends and participate in code reviews.",
    "Help a senior engineer lead code reviews under their guidance.",
    "Participate in design and code reviews and help the engineering team test updates.",
    "Conduct design and code reviews and help automate releases.",
])
def test_routine_review_does_not_imply_leadership(line):
    from jobagent.pipeline.qualifications import missing_ownership
    assert not missing_ownership([line], [])


@pytest.mark.parametrize("line", [
    "Build data pipelines.",
    "Maintain production ETL pipelines in Python.",
    "Operate ELT pipelines.",
    "Build scalable ETL/ELT pipelines.",
    "Build data and ML pipelines.",
    "Own streaming ingestion pipelines.",
    "Build and maintain feature pipelines.",
    "You will run ML pipelines.",
    "Develop machine learning pipelines.",
    "Maintain the training pipeline.",
    "Build and maintain model training pipelines.",
    "Operate ML training and inference pipelines.",
    "Advise the sales team and build data pipelines.",
    "Manage batch inference pipelines.",
    "Create MLOps pipelines.",
    "Maintain a distributed data processing pipeline.",
    "Experience building data ingestion pipelines.",
    "Run pipelines for model training.",
    "Our engineers handle releases, while you maintain data pipelines.",
    "Develop and maintain batch-oriented ML pipelines and inference workflows.",
    "Build and maintain end-to-end data science and machine learning pipelines.",
    "Build and maintain scalable pipelines that process large, varied image datasets.",
    "Build and maintain batch, streaming and real-time pipelines in Python, PySpark and Spark.",
    "Design, build and operate low-latency services and streaming pipelines that compute features for fraud decisions.",
    "Develop, deploy and maintain models and data pipelines on a cloud platform.",
    "Build and maintain data models, pipelines, targeting logic and automated workflows.",
    "Own the curation, augmentation and evaluation pipelines behind our models.",
    "Own the geospatial pipelines and model components assigned to you.",
    "Build and maintain pipelines that consolidate vulnerability scans, asset inventory and configuration baselines.",
    "Develop and maintain CI/CD pipelines that automate model training, testing and deployment.",
    "Built parallel audio extraction pipelines for field recordings.",
    "Manage collectors, queues, and fault-tolerant pipelines that stream telemetry.",
    "Operate pipelines for nightly genome annotation.",
    "Own the sales forecast and build data pipelines for sensor readings.",
    "Created and ran ELT workflows and warehouse jobs.",
    "We review the deal pipeline but you run event processing pipelines.",
    "Build analytics pipelines for monthly usage reports.",
    "Own the in-house data pipelines.",
    "Build and maintain data pipelines and dashboards.",
    "Build data pipelines and review performance with your team.",
    "Develop forecasting pipelines that predict product demand.",
    "Build dashboards, tables and ETL pipelines.",
    "Maintain customer data pipelines that feed the warehouse.",
])
def test_candidate_operates_a_technical_pipeline(line):
    from jobagent.pipeline.qualifications import missing_ownership
    assert missing_ownership([line], [("Maintained a sales pipeline.", "Employment")]) == {
        "maintained pipelines": line.split("while ")[-1]}
    assert not missing_ownership([line], [("Built ELT pipelines.", "Employment")])


@pytest.mark.parametrize("line", [
    *(f"Maintain the {kind} pipeline." for kind in (
        "sales", "bookings", "partner", "acquisition", "M&A", "corporate development", "target",
        "deal", "candidate", "qualified", "sales data", "customer acquisition", "marketing", "recruiting")),
    "Own pipeline reporting for the finance team.",
    "Operate weekly pipeline reviews.",
    "Own pipeline forecasting and bookings.",
    "Maintain data pipeline reporting.",
    "Own data pipeline reviews.",
    "Maintain forecasts for data pipelines.",
    "Maintain a qualified pipeline of acquisition targets.",
    "Maintain ETL pipeline dashboards.",
    "Analyze sales data, relying on the Data Engineer to operate production pipelines.",
    "You will rely on the Data Engineer to operate production data pipelines.",
    "Our analysts maintain ETL pipelines.",
    "Our Data Engineering team, which builds and operates ETL pipelines, supplies reports.",
    "The platform team runs the feature pipelines.",
    "Work with an engineer who owns the ingestion pipelines.",
    "A separate developer will build and maintain the ETL pipelines.",
    "Help maintain data pipelines under the guidance of a senior engineer.",
    "Under your mentor's supervision, build training pipelines.",
    "Under the guidance of a colleague, you will maintain data pipelines.",
    "Assist in building robust ML pipelines.",
    "You will not maintain data pipelines.",
    "Monitor reports built from ML pipelines.",
    "Work with a team that maintains production data pipelines.",
    "Maintain CI/CD pipelines.",
    "Maintain dashboards supplied by data pipelines.",
    "Run pipeline and readiness reviews, business reviews and launch tracking.",
    "Own forecast, pipeline, activity and territory reporting for three business units.",
    "Own pipeline reporting and forecasting for the sales team.",
    "Build and maintain the acquisition target pipeline; screen and profile targets.",
    "Manage and maintain the corporate development pipeline, including proprietary sourcing pipelines.",
    "Own target pipeline prioritization and evaluate strategic fit.",
    "You own the program and are measured on the qualified pipeline it generates.",
    "Maintain our reporting processes, spanning key sales pipeline and productivity metrics.",
    "Help maintain and validate data pipelines. Assist in developing ETL processes under guidance.",
    "Communicate defects while relying on the Data Engineer to operate production pipelines.",
    "Knowledge of best practices for maintaining machine learning pipelines.",
    "Build a pipeline of prospective partners.",
    "Manage a recruiting pipeline for the engineering department.",
    "Own quarterly pipeline and territory forecasts.",
    "Maintain a wiki about the team's ingestion pipelines.",
    "Run automated tests against data from feature pipelines.",
    "Understanding of how to operate event processing pipelines.",
    "Own the warehouse but assist with running ingestion pipelines.",
    "A separate team owns the pipelines that update the model.",
    "Build out a dashboard to monitor the production pipeline.",
    "Develop model documentation. Observe nightly training pipelines.",
    "Track progress on your own pipelines.",
    "Maintain our opportunity pipeline.",
    "Build a strong pipeline to meet regional sales goals.",
    "Contribute to building ML pipelines.",
    "They maintain the data pipelines and you test the interface.",
    "Follow instructions on how to maintain data pipelines.",
    "The platform group builds, runs and maintains the training pipelines.",
])
def test_non_operating_pipeline_contexts(line):
    from jobagent.pipeline.qualifications import missing_ownership
    assert not missing_ownership([line], [])


@pytest.mark.parametrize("heading", [
    "Required", "Required Skills", "Required Skills & Qualifications",
    "Required Qualifications, Capabilities and Skills", "Required Background / Skills",
    "Must Have Skills", "Must-haves", "Basic Qualifications", "Minimum Requirements for the Role",
])
def test_whole_required_labels_in_posting_and_site(heading):
    from jobagent.pipeline.descriptions import qualification_inputs
    from jobagent.pipeline.review_sections import sections
    skill = "Strong knowledge of demand forecasting."
    duty = "Analyze grocery orders."
    for label in (heading, heading + ":", f"**{heading}**", f"**{heading}:**", f"**{heading}**:", f"__{heading}__"):
        text = f"Responsibilities\n{duty}\n{label}\n{skill}\nPreferred qualifications\nExperience with ice cream."
        assert qualification_inputs(text) == ([skill], duty)
        assert [(s.kind, s.lines) for s in sections(text)][1] == ("required", (skill,))


@pytest.mark.parametrize("heading", [
    "Required to travel", "Required to travel twice a month.", "Required skills include data analysis.",
    "Required Skills & Qualifications: You can communicate well.",
    "Required: regular travel", "Who you are", "About you", "Skills",
])
def test_no_new_heading_for_sentence_or_generic_label(heading):
    from jobagent.pipeline.descriptions import qualification_inputs
    from jobagent.pipeline.review_sections import sections
    text = f"Responsibilities\n{heading}\nAnalyze weekly sales."
    required, duties = qualification_inputs(text)
    assert "Analyze weekly sales." in duties and "Analyze weekly sales." not in required
    if heading.startswith("Required"):
        assert list(sections(text))[-1].kind == "duty"
