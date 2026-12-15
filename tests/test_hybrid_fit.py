"""Controlled before/after checks. The job text, model verdicts and résumé are synthetic."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json

import pytest

from jobagent.cli import main
from jobagent.db import SCORE_REVISION, StoredJob, connect_db, read_stored_jobs, save_job_score, save_jobs
from jobagent.pipeline import availability
from jobagent.pipeline.audit import audit_summary
from jobagent.pipeline.filters import EligibilityDecision
from jobagent.pipeline.fit import classical_fit
from jobagent.pipeline.matching import Requirements
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.qualifications import CRITERIA_VERSION
from jobagent.pipeline.triage import CandidateProfile, _score_job, triage_database
from test_triage import _answer, _mock_local_model


TASKS = ["Analyze product metrics with SQL.", "Design controlled experiments on pricing.",
         "Build demand forecasts with Python.", "Prepare weekly materials for regional leaders."]
BODY = "Responsibilities\n" + "\n".join(TASKS)
FACTS = {"metrics": "Tracked product KPIs in SQL.", "experiments": "Ran A/B tests on pricing.",
         "forecast": "Built time series forecasts with Python.", "slides": "Prepared a quarterly presentation."}
ORIGINS = dict.fromkeys(FACTS, "Employment")


def test_classical_component_counts_distinct_skills_alternatives_and_weighted_required_terms():
    role = ("Responsibilities\nForecast demand.\nBuild demand forecasts.\n"
            "Requirements\nStrong SQL skills.\nProficiency in Python or R.\n"
            "Preferred qualifications\nExperience with PyTorch and Java.")
    plan = Requirements.extract(role)
    for text in ("SQL SQL SQL and R", "SQL and Python", "Wrote PostgreSQL queries and used R"):
        score = classical_fit(plan, {"f": text}, {}, 4, None)
        assert (score.matched, score.total, score.score) == (2, 3, 8)
    half_tenure = classical_fit(plan, {"f": "SQL and Python"}, {}, 2, 4)
    assert half_tenure.score == 7.4
    assert classical_fit(plan, {"f": "R&D project. No SQL. Never used Python."}, {}, 4, None).score == 0


def test_credit_for_projects_and_transferable_skills_without_inventing_tenure():
    plan = Requirements.extract("Responsibilities\nDesign randomized experiments and forecast demand.")
    profile = {"x": "Conducted A/B tests and compared time series."}
    for origin, expected in (("Employment", 10), ("Independent project", 9), ("Education", 6.5)):
        assert classical_fit(plan, profile, {"x": origin}, None, None).score == expected
    assert classical_fit(Requirements.extract("Analyze emerging needs."), profile, {}, 2, None).score is None


def test_replay_summary_only_exposes_numeric_components():
    private = {"classical": 10., "semantic": 7.875, "second_look": True,
               "matched": "private", "other": "private"}
    summary, = audit_summary([{"job_id": 1, "saved": {}, "replay": {
        "fit": 8, "work_alignment": 7, "assessment": {"components": private}}}])
    assert summary["replay"]["fit_inputs"] == {"classical": 10., "semantic": 7.875, "second_look": True}
    assert "private" not in json.dumps(summary)


class Reviewer:
    model = "fixture"

    def __init__(self, gap_line, gap_kind, cited, verdict, work, remaining):
        self.gap_line, self.gap_kind, self.cited = gap_line, gap_kind, cited
        self.verdict, self.work, self.remaining = verdict, work, remaining
        self.prompts = []

    def complete(self, prompt, schema, **kwargs):
        self.prompts.append(prompt)
        fields = schema["properties"]
        if "track" in fields:
            return json.dumps(dict(_answer("work", schema), work_alignment=self.work))
        if "checks" in fields:
            lines = json.loads(prompt.split("Job criteria by number\n")[1].splitlines()[0])
            answer = _answer("qualifications", schema)
            for check in answer["checks"]:
                line = lines[str(check["requirement"])]
                if line == self.gap_line:
                    check.update(material_gap=self.gap_kind, resume_id=self.cited)
                else:
                    check["resume_id"] = next((k for s, k in zip(TASKS, FACTS) if line == s), "slides")
        else:
            stage = "scope" if "uncovered_requirement" in fields else "evidence"
            answer = _answer(stage, schema)
            answer["verdicts"] = [v.copy() for v in answer["verdicts"]]
            if stage == "scope":
                answer["uncovered_requirement"] = self.remaining
            pairs = json.loads(prompt.split("Requirement and evidence pairs\n")[1])
            for pair, verdict in zip(pairs, answer["verdicts"], strict=True):
                if pair["requirement"] == self.gap_line:
                    if stage == "scope":
                        verdict["support"] = self.verdict
                    else:
                        verdict["supported"] = self.verdict != "reject"
        return json.dumps(answer)


@pytest.fixture
def score(postings):
    def run(*, text=BODY, line=TASKS[-1], kind="other", cited="slides", verdict="partial",
            work=8, facts=FACTS, remaining=None):
        job = replace(Job(**postings[0]), raw_text=text)
        decision = EligibilityDecision(StoredJob(1, job, "", False), "unknown", "low", "eligible", ("da",))
        profile = CandidateProfile(facts, ("Private quantitative goal.",), 4, dict.fromkeys(facts, "Employment"))
        model = Reviewer(line, kind, cited, verdict, work, remaining)
        result, attempts = _score_job(model, decision, profile, {"da": "Analyze experiments."})
        assert all("Private quantitative goal" not in p for p in model.prompts[1:])
        assert all(fact not in model.prompts[0] for fact in facts.values())
        return result, attempts

    return run


def test_one_partial_duty_is_weighted_after_verification_and_disclosed(score):
    for work in (4, 9):
        result, attempts = score(work=work)
        assert [a["stage"] for a in attempts] == ["work", "qualifications", "evidence", "scope"]
        parts = result["assessment"]["components"]
        assert parts["second_look"] and parts["initial_fit"] == 6
        assert parts["classical"] == 10 and parts["semantic"] == 7.875
        assert parts["classical_weight"] == .3 and parts["decision"] == "blended"
        assert (result["work_alignment"], result["fit"]) == (work, 8)
        assert result["assessment"]["checks"][-1]["support"] == "partial"
        assert "Partial duty" in result["reason"] and result["evidence"][0] == TASKS[-1]


def test_missing_duty_carries_zero_credit_and_no_fabricated_citation(score):
    result, attempts = score(cited=None)
    check = result["assessment"]["checks"][-1]
    assert check["support"] == "missing" and not check["ids"]
    assert len(attempts[-1]["criteria"]) == 3
    assert result["assessment"]["components"]["semantic"] == 6.75
    assert result["fit"] == 8 and "Unproven duty" in result["reason"]


def test_weak_coverage_cannot_be_carried_by_optimistic_model_or_unrelated_skills_list(score):
    poor = dict.fromkeys(FACTS, "Organized quarterly planning meetings.")
    # Even a model claiming all criteria are met cannot override missing tools.
    result, _ = score(facts=poor, line=None)
    assert result["fit"] < 8
    filled = dict(FACTS, metrics="Used SQL.", experiments="Communicated project updates.",
                  forecast="Used Python.", other="Skills: metrics, A/B tests, pricing, forecasting.")
    result, _ = score(facts=filled)
    assert result["fit"] < 8
    # Missing domain terms can change the result even with identical semantic grades.
    body = "Responsibilities\nAnalyze dashboards, credit risk and financial models.\nPrepare market sizing reports."
    strong = dict(FACTS, slides="Prepared dashboards and financial models for credit risk and market sizing.")
    a, _ = score(text=body, line=None, facts=strong)
    b, _ = score(text=body, line=None, facts=poor)
    assert a["fit"] == 8 and b["fit"] < 8
    assert a["assessment"]["components"]["semantic"] == b["assessment"]["components"]["semantic"] == 9


@pytest.mark.parametrize(("verdict", "passed"), [("meets", True), ("reject", False), ("partial", False), ("missing", False)])
def test_retrieved_fact_for_required_tool_must_pass_both_independent_reviews(score, verdict, passed):
    line = "Proficiency with SQL and product metrics."
    result, attempts = score(text=BODY + "\nRequirements\n" + line, line=line, kind="tool", cited=None, verdict=verdict)
    assert attempts[2]["alternative_ids"] == {1: "metrics"}
    assert (result["fit"] >= 8) == passed
    assert [a["stage"] for a in attempts][-1] == ("evidence" if verdict == "reject" else "scope")
    check = result["assessment"]["checks"][0]
    if passed:
        assert check["ids"] == ["metrics"] and check["support"] == "meets"
        assert result["assessment"]["components"]["initial_fit"] == 6
    else:
        assert check["gap"] == "tool"
        assert check["support"] == ("partial" if verdict == "partial" else "missing")


@pytest.mark.parametrize(("line", "cited", "expected"), [
    ("Proficiency with SQL and Python.", None, {"metrics", "forecast"}),
    ("Design pricing experiments and analyze product metrics in SQL.", "experiments", {"metrics", "experiments"}),
    ("Use SQL and Python to design pricing experiments.", "forecast", {"metrics", "forecast", "experiments"}),
    ("Build demand forecasts using Python.", "forecast", {"forecast"}),
])
def test_disputed_evidence_can_include_cited_and_complementary_facts(score, line, cited, expected):
    result, attempts = score(text=BODY + "\nRequirements\n" + line, line=line, kind="method",
                             cited=cited, verdict="meets")
    parts = result["assessment"]["components"]
    assert parts["decision"] == "blended" and parts["second_look"] and parts["classical_weight"] == .3
    assert (result["work_alignment"], result["fit"]) == (8, 8)
    assert [a["stage"] for a in attempts] == ["work", "qualifications", "evidence", "scope"]
    check = result["assessment"]["checks"][0]
    assert check["requirement"] == line and check["support"] == "meets" and "gap" not in check
    assert set(check["ids"]) == expected
    assert all(t["reviewed_ids"][1] == check["ids"] for t in attempts[2:])


@pytest.mark.parametrize("verdict", ["reject", "partial", "missing"])
def test_a_disputed_combination_requires_both_reviewers(score, verdict):
    line = "Proficiency with SQL and Python."
    result, attempts = score(text=BODY + "\nRequirements\n" + line, line=line, kind="tool",
                             cited="forecast", verdict=verdict)
    parts = result["assessment"]["components"]
    assert parts["classical"] == 10 and parts["limits"] == ["required tool"]
    assert result["fit"] < 8 and len(attempts) == (3 if verdict == "reject" else 4)
    first = result["assessment"]["checks"][0]
    assert first["gap"] == "tool"
    assert set(first["ids"]) == ({"forecast", "metrics"} if verdict == "partial" else set())


def test_text_retrieval_can_propose_an_unlisted_competency_without_fabricating_one(score):
    line = "Conduct customer interviews and synthesize findings."
    text = BODY + "\nRequirements\n" + line
    good, attempts = score(text=text, line=line, kind="scope", cited=None, verdict="meets",
                           facts={**FACTS, "study": "Conducted customer interviews and summarized findings."})
    assert good["fit"] == 8 and attempts[2]["reviewed_ids"] == {1: ["study"]}
    poor, attempts = score(text=text, line=line, kind="scope", cited=None, verdict="meets",
                           facts={**FACTS, "study": "Prepared a weekly customer report."})
    assert poor["fit"] < 8 and len(attempts) == 2


@pytest.mark.parametrize("line,extra", [
    ("Proficiency with SQL and Java.", "Skills: Java"),
    ("Proficiency with SQL and Java.", "Never used Java."),
    ("Maintain production ETL pipelines in SQL.", "Built an ETL pipeline for a course."),
    ("Use SQL, Python, Tableau and Java.", "Developed Java services."),
])
def test_incomplete_or_unrelated_facts_do_not_trigger_a_rescue(score, line, extra):
    result, attempts = score(text=BODY + "\nRequirements\n" + line, line=line, kind="tool",
                             cited=None, verdict="meets",
                             facts={**FACTS, "extra": extra, "dashboard": "Built Tableau dashboards."})
    assert result["fit"] < 8 and len(attempts) == 2


def test_single_disputed_check_needs_more_than_a_single_tool(score):
    line = "Proficiency with SQL."
    result, attempts = score(text="Requirements\n" + line, line=line, kind="tool", cited="metrics", verdict="meets")
    assert result["fit"] < 8 and len(attempts) == 2


def test_separate_projects_cannot_be_combined_to_imply_production_experience(score):
    line = "Deploy Python forecasts to production."
    facts = {**FACTS, "forecast": "Deployed Python scripts for a course.",
             "example": "Analyzed historic forecasts from a production system."}
    result, attempts = score(text=BODY + "\nRequirements\n" + line, line=line, kind="scope",
                             cited="example", verdict="meets", facts=facts)
    assert result["fit"] < 8 and len(attempts) == 2
    assert result["assessment"]["components"]["limits"] == ["required scope"]


def test_actual_scope_and_required_gaps_are_never_averaged_away(score):
    for line, section, gap in [
        ("Operate production model serving infrastructure.", "Responsibilities", "scope"),
        ("Maintain an active professional license.", "Requirements", "credential"),
        ("Prepare weekly materials for regional leaders.", "Requirements", "other"),
        ("Own business metrics and their definitions.", "Responsibilities", "ownership"),
        ("5 years of relevant experience.", "Requirements", "tenure"),
        ("3 years of machine learning experience.", "Requirements", "tenure"),
    ]:
        text = BODY.rsplit("\n", 1)[0] + f"\n{section}\n{line}"
        result, _ = score(text=text, line=line, kind=gap, cited=None)
        assert result["fit"] < 8, line


def test_remaining_uncovered_requirement_preserves_cap(score):
    body = BODY + "\nRequirements\nProficiency with SQL and product metrics."
    result, _ = score(text=body, line=None, remaining=TASKS[-1])
    assert result["fit"] == 7 and "Coverage gap" in result["reason"]


def test_recheck_retries_only_eligible_unseen_misses_once_without_reserving_or_sending(
    database, sample_data, postings, monkeypatch, capsys,
):
    base = replace(Job(**postings[0]), raw_text=BODY)
    for i in range(1, 11):
        location = "Boston, MA" if i == 6 else "Toronto, Canada" if i == 8 else base.location
        save_jobs(database, [replace(base, title=f"Data Analyst {i}", dedupe_key=str(i),
                                     location=location, url=f"https://example.test/posting/{i}")])
        if i == 10:
            continue
        assessment = {"criteria_version": 2, "checks": [{"support": "unverified"}, {"gap": "other"}]}
        if i == 7:
            assessment["checks"][1]["gap"] = "tenure"
        save_job_score(database, i, "fixture-local", dict(
            assessment=assessment, track="da", fit=4 if i == 9 else 6, work_alignment=7, years_required=None,
            work_mode="hybrid", reason="old", evidence=[], flags=[],
        ))
    with connect_db(database) as db:
        db.execute("INSERT INTO feedback(job_id,action) VALUES (2,'applied'),(3,'skip')")
        db.execute("INSERT INTO picks(job_id,pick_date,track,rank,score_revision,discord_message_id) "
                   "VALUES(4,'2026-01-01','da',1,?,'1234')", (SCORE_REVISION,))
        db.execute("INSERT INTO job_availability SELECT id, url, 'closed','fixture', url, 0, ? FROM jobs WHERE id=5",
                   ((datetime.now(UTC) + timedelta(days=1)).timestamp(),))

    path = database.parent / "master_resume.yaml"
    path.write_text(json.dumps({"professional_experience_years": 4, "bullets": [
        {"id": k, "text": text, "kind": "employment"} for k, text in FACTS.items()]}))
    started, probed = [], []

    @contextmanager
    def server(settings, project_dir):
        started.append(project_dir)
        yield

    def serve(stage, schema, requests):
        return json.loads(reviewer.complete(requests[-1]["messages"][-1]["content"], schema))

    def check(url, title, now):
        probed.append(url)
        return availability.Availability("active", "fixture", url)

    reviewer = Reviewer(TASKS[-1], "other", "slides", "partial", 8, None)
    monkeypatch.setattr(availability, "probe", check)
    monkeypatch.setattr("jobagent.cli.model_server", server)
    requests = _mock_local_model(monkeypatch, serve)
    config = sample_data.parent / "config.yaml"
    args = ["--data-dir", str(database.parent), "triage", "--config", str(config), "--recheck-misses"]
    assert main(args) == 0
    report = capsys.readouterr().out
    assert "#1 · fit 6 → 8" in report and "1 verified job available" in report and "/posting/1" in report
    assert main(args) == 0
    assert "queued 0" in capsys.readouterr().out
    assert started == [config.parent] and len(requests) == 4 and len(probed) == 1
    with connect_db(database, read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM picks").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM job_scores").fetchone()[0] == 9
        assert db.execute("SELECT COUNT(*) FROM feedback").fetchone()[0] == 2
        old = json.loads(db.execute("SELECT assessment FROM job_scores WHERE job_id=1").fetchone()[0])
        assert old["previous"] == {"fit": 6, "work_alignment": 7}
        assert old["criteria_version"] == CRITERIA_VERSION
    assert not next(read_stored_jobs(database)).recheck
    # Normal triage still picks up a fresh job that the targeted run left untouched.
    assert triage_database(database, config, path).scored == 1


def test_named_tools_keep_conjunctions_and_ignore_unrelated_or():
    from jobagent.pipeline.fit import named_skill_gap

    assert named_skill_gap("SQL and either Python or R.", "Used Python for forecasting.")
    assert not named_skill_gap("SQL and either Python or R.", "Used SQL and R.")
    assert named_skill_gap("SQL and Python or R.", "Used Python.")
    assert not named_skill_gap("Python or R.", "Used Python for forecasting.")
    assert named_skill_gap("SQL proficiency.", "No SQL experience.")
    assert not named_skill_gap("R&D experience.", "Designed experiments.")
    assert not named_skill_gap("Power BI, Tableau or similar tools.", "Designed Looker dashboards.")


def test_previous_hybrid_misses_use_local_evidence_before_loading_model(
    database, sample_data, postings, monkeypatch, capsys,
):
    line = "Proficiency with SQL and Python."
    missing = "Proficiency with SQL and Kubernetes."
    base = Job(**postings[0])
    for i in range(1, 8):
        criterion = missing if i == 2 else line
        posting = replace(base, title=f"Product Analyst {i}", dedupe_key=str(i), url=f"https://example.org/{i}",
                          raw_text=BODY + "\nRequirements\n" + criterion)
        assert save_jobs(database, [posting]) == 1
        parts = {"decision": "blended" if i == 5 else "limited", "second_look": i == 3}
        assessment = {"criteria_version": 3, "components": parts,
                      "checks": [{"type": "required", "requirement": criterion,
                                  "gap": "tenure" if i == 4 else "tool", "support": "partial"},
                                 {"type": "duty", "requirement": TASKS[1], "support": "unverified"}]}
        assert save_job_score(database, i, "fixture-local", dict(
            assessment=assessment, track="da", fit=8 if i == 7 else 6, work_alignment=7,
            years_required=None, work_mode="remote", reason="prior", evidence=[], flags=[]))
    with connect_db(database) as db:
        db.execute("INSERT INTO feedback(job_id,action) VALUES(6,'applied')")
    profile = database.parent / "master_resume.yaml"
    profile.write_text(json.dumps({"bullets": [{"id": k, "text": text} for k, text in FACTS.items()]}))
    reviewer = Reviewer(line, "tool", "forecast", "meets", 7, None)
    def serve(stage, schema, requests):
        return json.loads(reviewer.complete(requests[-1]["messages"][-1]["content"], schema))

    starts = []
    @contextmanager
    def server(settings, project_dir):
        starts.append(project_dir)
        yield

    requests = _mock_local_model(monkeypatch, serve)
    monkeypatch.setattr("jobagent.cli.model_server", server)
    args = ["--data-dir", str(database.parent), "triage", "--config", str(sample_data.parent / "config.yaml"),
            "--recheck-misses"]
    assert main(args) == 0
    report = capsys.readouterr().out
    assert "checked locally 2 · skipped without enough supporting evidence 1" in report
    assert "#1 · fit 6 → 8" in report and "Triage queued 1" in report
    assert "Second reviews 1 · blended 1" in report and "2 verified jobs available" in report
    assert main(args) == 0
    assert "Triage queued 0" in capsys.readouterr().out
    assert len(starts) == 1 and len(requests) == 4
    with connect_db(database, read_only=True) as db:
        assert db.execute("SELECT job_id FROM job_scores WHERE json_extract(assessment,'$.criteria_version')=4").fetchall() == [(1,)]
        assert db.execute("SELECT job_id FROM feedback").fetchall() == [(6,)]
        assert not db.execute("SELECT * FROM picks").fetchall()


def test_unrelated_keyword_lists_cannot_cover_one_missing_duty(score):
    body = "Responsibilities\nAnalyze product KPIs.\nBuild forecasts.\nPrepare weekly materials for regional leaders."
    facts = dict.fromkeys(FACTS, "Prepared presentations.")
    facts["extra"] = "Skills: metrics, forecasting."
    result, _ = score(text=body, facts=facts)
    assert result["assessment"]["components"]["matched"] == 2
    assert result["assessment"]["components"]["decision"] == "unresolved"
    assert result["fit"] < 8


def test_automatic_recheck_requires_completed_scope_verification_and_survives_retry(
    database, sample_data, postings, monkeypatch,
):
    base = replace(Job(**postings[0]), raw_text=BODY)
    save_jobs(database, [base])
    save_job_score(database, 1, "fixture-local", dict(
        assessment={"criteria_version": 2, "checks": [{"support": "unverified"}, {"gap": "scope"}]},
        track="da", fit=6, work_alignment=8, years_required=None, work_mode="remote",
        reason="old", evidence=[], flags=[],
    ))
    profile = database.parent / "master_resume.yaml"
    profile.write_text(json.dumps({"bullets": [{"id": k, "text": text} for k, text in FACTS.items()]}))
    config = sample_data.parent / "config.yaml"
    reviewer = Reviewer(TASKS[-1], "scope", "slides", "partial", 8, None)
    broken = True

    def serve(stage, schema, requests):
        if stage == "scope" and broken:
            return {}
        return json.loads(reviewer.complete(requests[-1]["messages"][-1]["content"], schema))

    calls = _mock_local_model(monkeypatch, serve)
    deferred = {}
    run = triage_database(database, config, profile, report_deferred=deferred.__setitem__)
    assert run.scored == 0 and deferred == {1: "scope validation"}
    assert triage_database(database, config, profile, skip_ids=deferred).queued == 0
    with connect_db(database, read_only=True) as db:
        assert db.execute("SELECT fit FROM job_scores").fetchall() == [(6,)]
        assert db.execute("SELECT count(*) FROM picks").fetchone() == (0,)
    calls.clear()
    broken = False
    # The following night, a normal run recovers. Work is reused and the old fit is kept for comparison.
    assert triage_database(database, config, profile).scored == 1
    assert [call["stage"] for call in calls] == ["qualifications", "evidence", "scope"]
    assert triage_database(database, config, profile).queued == 0
    with connect_db(database, read_only=True) as db:
        assert db.execute("SELECT fit, json_extract(assessment, '$.previous.fit') FROM job_scores").fetchall() == [(8, 6)]
