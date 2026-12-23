"""Controlled before/after checks. The job text, model verdicts and résumé are synthetic."""

from dataclasses import replace
import json

import pytest

from jobagent.db import StoredJob
from jobagent.pipeline.audit import audit_summary
from jobagent.pipeline.filters import EligibilityDecision
from jobagent.pipeline.fit import classical_fit
from jobagent.pipeline.matching import Requirements
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.qwen_research import CandidateProfile, _score_job
from test_qwen_research import _answer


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
        if "matches" in fields:
            return json.dumps(_answer("fact_search", schema))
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
    assert poor["fit"] < 8 and [a["stage"] for a in attempts] == ["work", "qualifications", "fact_search"]
    assert not poor["assessment"]["components"]["second_look"]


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


def test_named_tools_keep_conjunctions_and_ignore_unrelated_or():
    from jobagent.pipeline.fit import named_skill_gap

    assert named_skill_gap("SQL and either Python or R.", "Used Python for forecasting.")
    assert not named_skill_gap("SQL and either Python or R.", "Used SQL and R.")
    assert named_skill_gap("SQL and Python or R.", "Used Python.")
    assert not named_skill_gap("Python or R.", "Used Python for forecasting.")
    assert named_skill_gap("SQL proficiency.", "No SQL experience.")
    assert not named_skill_gap("R&D experience.", "Designed experiments.")
    assert not named_skill_gap("Power BI, Tableau or similar tools.", "Designed Looker dashboards.")


def test_unrelated_keyword_lists_cannot_cover_one_missing_duty(score):
    body = "Responsibilities\nAnalyze product KPIs.\nBuild forecasts.\nPrepare weekly materials for regional leaders."
    facts = dict.fromkeys(FACTS, "Prepared presentations.")
    facts["extra"] = "Skills: metrics, forecasting."
    result, _ = score(text=body, facts=facts)
    assert result["assessment"]["components"]["matched"] == 2
    assert result["assessment"]["components"]["decision"] == "unresolved"
    assert result["fit"] < 8


# Numeric coverage values mirror the two live reports. These are constructed
# roles with known ground truth, not reconstructions of the private postings.
TRANSFER = "Translate consumer patterns into commercial recommendations."
RELATED = "Recommended promotions after reviewing shopper behavior."


def _disagreement(postings, *, weak=False, matches=None, verdict="meets", additional=""):
    final = "Analyze credit allocation with SQL." if weak else TASKS[0]
    body = f"Requirements\n{TRANSFER}\nResponsibilities\n{TASKS[1]}\n{final}" + additional
    job = replace(Job(**postings[0]), raw_text=body)
    decision = EligibilityDecision(StoredJob(1, job, "", False), "unknown", "low", "eligible", ("da",))
    facts = {**FACTS, "study": RELATED, "list": "Skills: consumer trends."}
    if weak:
        facts["metrics"] = "Queried lending limits and borrower balances with SQL."
    profile = CandidateProfile(facts, ("Private work goal.",), 4, dict.fromkeys(facts, "Employment"))

    class SearchReviewer(Reviewer):
        def complete(self, prompt, schema, **kwargs):
            fields = schema["properties"]
            if "matches" in fields:
                assert TRANSFER in prompt and RELATED in prompt and TASKS[1] not in prompt
                assert "Private work goal." not in prompt and "Skills:" not in prompt
                assert fields["matches"]["minItems"] == fields["matches"]["maxItems"] == 1
                assert kwargs["max_tokens"] == 192
                return json.dumps({"matches": [["study"]] if matches is None else matches})
            answer = json.loads(super().complete(prompt, schema, **kwargs))
            if "checks" in fields:
                lines = json.loads(prompt.split("Job criteria by number\n")[1].splitlines()[0])
                for c in answer["checks"]:
                    line = lines[str(c["requirement"])]
                    if weak and line == TASKS[1]:
                        c.update(material_gap="method", resume_id=None)
                    if line == final:
                        c["resume_id"] = "metrics"
            return json.dumps(answer)
    reviewer = SearchReviewer(TRANSFER, "scope", None, verdict, 9 if weak else 6, None)
    return _score_job(reviewer, decision, profile, {"da": "Tasks."})


@pytest.mark.parametrize(("weak", "coverage", "initial", "work"), [(False, 10., 6, 6), (True, 7.5, 5, 9)])
def test_strong_skill_disagreement_gets_isolated_fact_search_then_two_reviews(postings, weak, coverage, initial, work):
    result, attempts = _disagreement(postings, weak=weak)
    assert [a["stage"] for a in attempts] == ["work", "qualifications", "fact_search", "evidence", "scope"]
    parts = result["assessment"]["components"]
    assert (parts["classical"], parts["initial_fit"], parts["semantic"]) == (coverage, initial, 9)
    assert parts["second_look"] and parts["fact_search"] and parts["decision"] == "blended"
    assert (result["work_alignment"], result["fit"]) == (work, 8)
    assert attempts[3]["reviewed_ids"] == attempts[4]["reviewed_ids"]
    assert attempts[3]["reviewed_ids"][1] == ["study"]
    if weak:
        assert attempts[3]["reviewed_ids"][2] == ["experiments"]


@pytest.mark.parametrize(("verdict", "matches", "last"), [
    ("meets", [[]], "fact_search"), ("reject", None, "evidence"),
    ("missing", None, "scope"), ("partial", None, "scope"),
])
def test_retrieval_cannot_grant_credit_or_erase_a_required_gap(postings, verdict, matches, last):
    result, attempts = _disagreement(postings, matches=matches, verdict=verdict)
    assert result["fit"] < 8 and attempts[-1]["stage"] == last
    parts = result["assessment"]["components"]
    assert parts["classical"] == 10 and parts["fact_search"]
    assert parts["semantic"] is None and parts["limits"] == ["required scope"]


@pytest.mark.parametrize("matches", [[["invented"]], [["study", "study"]], [["list"]], [[], []]])
def test_invalid_search_citations_fail_closed(postings, matches):
    result, attempts = _disagreement(postings, matches=matches)
    assert result is None and len(attempts) == 4
    assert all(a["failure_kind"] == "validation" and a["stage"] == "fact_search" for a in attempts[2:])


def test_low_coverage_and_tenure_limit_cannot_start_extra_search(postings):
    for extra in ("\nBuild predictive models in Java, R and Power BI.", "\nRequirements\n5 years of relevant experience."):
        result, attempts = _disagreement(postings, additional=extra)
        assert result["fit"] < 8
        assert not result["assessment"]["components"]["fact_search"]
        assert len(attempts) == 2


def test_missing_named_tool_is_protected_even_for_a_misclassified_gap(score):
    line = "Design pricing experiments on Kubernetes."
    result, attempts = score(text=BODY + "\nRequirements\n" + line, line=line, kind="scope", cited=None)
    assert result["assessment"]["components"]["classical"] >= 7.5
    assert result["fit"] < 8 and len(attempts) == 2


def test_two_disputed_criteria_can_go_straight_to_verification(postings):
    class ReviewerWithTwoDisputes(Reviewer):
        def complete(self, prompt, schema, **kwargs):
            answer = json.loads(super().complete(prompt, schema, **kwargs))
            if "checks" in answer:
                answer["checks"][1].update(material_gap="method", resume_id=None)
            return json.dumps(answer)
    job = replace(Job(**postings[0]), raw_text="Responsibilities\n" + "\n".join(TASKS[:3]))
    decision = EligibilityDecision(StoredJob(1, job, "", False), "unknown", "low", "eligible", ("da",))
    model = ReviewerWithTwoDisputes(TASKS[0], "tool", None, "meets", 8, None)
    result, attempts = _score_job(model, decision, CandidateProfile(FACTS, (), 4, ORIGINS), {"da": "Tasks."})
    assert [a["stage"] for a in attempts] == ["work", "qualifications", "evidence", "scope"]
    assert result["fit"] == 8 and result["assessment"]["components"]["initial_fit"] == 5
    assert len(attempts[-1]["reviewed_ids"]) == 2


def test_exact_graduation_cohort_cannot_be_met_with_an_unrelated_job_date(score):
    from jobagent.pipeline.qualifications import credential_gap
    cohort = "Working towards a degree with a graduation date of either December 2026 or May 2027."
    noise = "Grow your skills through pairing and code reviews."
    text = BODY + "\n" + noise + "\n" + cohort
    result, _ = score(text=text, line=None, facts={**FACTS, "school": "BA in economics, May 2020",
                                                  "job": "Product Analyst, December 2026"})
    assert result["fit"] == 3
    assert result["assessment"]["components"]["limits"] == ["credential"]
    assert result["assessment"]["checks"][0]["requirement"] == cohort
    assert "graduation date" in result["reason"]
    for date in ("Dec 2026", "May 2027"):
        assert not credential_gap([cohort], ["BS in Mathematics, expected " + date], 1)
    assert not credential_gap(["Graduate by May 2027.", "Graduation date of May 2027 preferred."], [], 1)
    assert cohort not in Requirements.extract(BODY + "\nPreferred qualifications\n" + cohort).required


def test_actual_production_ownership_survives_removing_another_teams_work(score):
    from jobagent.pipeline.qualifications import missing_ownership
    division = "Our analysts own reporting and metrics. You build models."
    scope = "You need experience shipping models to production and owning them after launch."
    text = BODY + "\n" + division + "\n" + scope
    result, _ = score(text=text, line=None)
    assert result["fit"] <= 7
    assert "ownership" in result["assessment"]["components"]["limits"]
    assert "production model ownership" in result["reason"]
    assert any(c.get("gap") == "ownership" and c["requirement"] == scope
               for c in result["assessment"]["checks"])
    assert all("Our analysts" not in c["requirement"] for c in result["assessment"]["checks"])
    shipped = "Deployed and monitored ranking models in production."
    assert not missing_ownership([scope], [(shipped, "Employment")])
    assert missing_ownership([scope], [(shipped, "Independent project")])
    assert missing_ownership([scope], [("Deployed a model to production.", "Employment"),
                                       ("Monitored analytical dashboards.", "Employment")])
    assert not missing_ownership([scope[:-1] + " preferred."], [])
