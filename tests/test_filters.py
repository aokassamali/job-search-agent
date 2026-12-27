from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import weakref

import pytest

from jobagent.cli import main
from jobagent.db import SCORE_REVISION, StoredJob, connect_db, save_jobs
from jobagent.pipeline import filters
from jobagent.pipeline.filters import application_effort, evaluate_job, filter_database, load_filter_policy
from jobagent.pipeline.locations import classify_location
from jobagent.pipeline.normalize import Job


CUTOFF = datetime(2026, 12, 2, 12, tzinfo=UTC)
NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)


@pytest.fixture
def policy(sample_data):
    return load_filter_policy(sample_data.parent / "config.yaml")


@pytest.fixture
def stored_job(postings):
    return StoredJob(1, Job(**postings[0]), "2026-12-08T10:00:00Z", False)


def test_filter_cache_is_run_scoped_and_never_reuses_actions_age_or_changed_postings(
    stored_job, policy, sample_data, monkeypatch,
):
    calls = []
    original = filters.normalized_duties
    def track(text):
        calls.append(text)
        return original(text)
    monkeypatch.setattr(filters, "normalized_duties", track)
    job = replace(stored_job, posting=replace(stored_job.posting, title="Data Analyst",
                  location="Chicago, IL", posted_at="2026-12-08", raw_text="Analyze experiments."))
    with filters.filter_session():
        assert evaluate_job(job, policy, cutoff=CUTOFF).eligible
        same = load_filter_policy(sample_data.parent / "config.yaml")
        assert evaluate_job(replace(job, id=2), same, cutoff=CUTOFF).job.id == 2
        assert evaluate_job(replace(job, already_seen=True), policy, cutoff=CUTOFF).reason == "already_seen"
        assert evaluate_job(job, policy, cutoff=CUTOFF + timedelta(days=60)).reason == "too_old"
        assert len(calls) == 1
        assert evaluate_job(job, policy, cutoff=CUTOFF, scored_years=6).reason == "required_experience_above_limit"
        changed = replace(job, posting=replace(job.posting, location="Toronto, Canada"))
        assert evaluate_job(changed, policy, cutoff=CUTOFF).reason == "outside_location"
        assert evaluate_job(job, replace(policy, maximum_required_years=7), cutoff=CUTOFF, scored_years=6).eligible
        assert len(calls) == 4
    assert evaluate_job(job, policy, cutoff=CUTOFF).eligible
    assert len(calls) == 5


def test_finished_screen_releases_posting_body(stored_job, policy):
    class Body(str):
        pass

    text = Body("Analyze experiments. The annual salary is $105,000.")
    ref = weakref.ref(text)
    with filters.filter_session():
        job = replace(stored_job, posting=replace(stored_job.posting, raw_text=text))
        assert evaluate_job(job, policy, cutoff=CUTOFF).eligible
    del job, text
    assert ref() is None


@pytest.mark.parametrize(
    ("title", "reason", "tracks"),
    [
        ("Senior Data Scientist", "eligible", ("ds",)),
        ("Software Engineer, Deep Learning", "eligible", ("mle",)),
        ("Software Engineer, Platform", "title_mismatch", ()),
        ("AI, Software Engineer", "eligible", ("mle",)),
        ("Applied AI / ML Engineer", "eligible", ("mle",)),
        ("Member of Technical Staff, Post-Training", "eligible", ("mle",)),
        ("Principal Member of Technical Staff, Post-Training", "title_denied", ()),
        ("Research Engineer Intern", "title_denied", ()),
        ("Data Analyst Internship", "title_denied", ()),
        ("Internal Product Analyst", "eligible", ("da",)),
        ("Director, Applied Scientist", "title_denied", ()),
        ("Staff Research Scientist", "title_denied", ()),
        ("Machine Learning Scientist", "eligible", ("ds", "mle")),
        ("HTML Engineer", "title_mismatch", ()),
        ("Business Analyst", "eligible", ("da",)),
        ("BI Analyst", "eligible", ("da",)),
        ("Business Intelligence Analyst", "eligible", ("da",)),
        ("Operations Research Analyst", "eligible", ("ds",)),
        ("Quantitative Analyst", "eligible", ("ds",)),
        ("Senior Data Solutions Analyst, People Analytics", "eligible", ("da",)),
        ("Senior Analyst, Data Analytics", "eligible", ("da",)),
        ("Marketing Insights Analyst, Growth Marketing", "eligible", ("da",)),
        ("Senior Applied AI/ML Scientist - Retailer Growth", "eligible", ("ds",)),
        ("Staff Applied AI/ML Scientist", "title_denied", ()),
        ("Business Operations Associate", "eligible", ("biz",)),
        ("Corporate Strategy Analyst", "eligible", ("biz",)),
        ("Corporate Development Associate", "excluded_title", ()),
        ("Strategy & Operations Analyst", "eligible", ("da", "biz")),
    ],
)
def test_track_queries_and_deny_terms(stored_job, policy, title, reason, tracks):
    job = replace(stored_job, posting=replace(stored_job.posting, title=title))

    decision = evaluate_job(job, policy, cutoff=CUTOFF)

    assert decision.reason == reason
    assert decision.tracks == tracks


def test_adjacent_analytics_title_needs_multiple_quantitative_duties(stored_job, policy):
    job = replace(stored_job.posting, title="Operations Partner",
                  raw_text="Write SQL to build client datasets.\nBuild self-serve reporting for leaders.")
    result = evaluate_job(replace(stored_job, posting=job), policy, cutoff=CUTOFF)
    assert (result.match_source, result.tracks) == ("description", ("da",))
    limited = replace(job, raw_text="Write SQL for the team.\nManage the office calendar.")
    assert evaluate_job(replace(stored_job, posting=limited), policy, cutoff=CUTOFF).reason == "title_mismatch"


def test_acquisition_duties_cannot_override_excluded_title(stored_job, policy):
    job = replace(stored_job.posting, title="Senior Analyst, Mergers and Acquisitions",
                  raw_text="Develop valuation models.\nConduct commercial due diligence.")
    candidate = replace(stored_job, posting=job)
    assert evaluate_job(candidate, policy, cutoff=CUTOFF).reason == "excluded_title"
    without_rule = replace(policy, title_exclusions=filters.TitleExclusions())
    result = evaluate_job(candidate, without_rule, cutoff=CUTOFF)
    assert (result.match_source, result.tracks) == ("description", ("biz",))


def test_deny_list_is_track_specific(stored_job, policy):
    rules = tuple(
        replace(track, denied_terms=("scientist",)) if track.name == "ds" else track
        for track in policy.tracks
    )
    candidate = replace(stored_job, posting=replace(stored_job.posting, title="Machine Learning Scientist"))

    result = evaluate_job(candidate, replace(policy, tracks=rules), cutoff=CUTOFF)

    assert result.tracks == ("mle",)
    assert result.eligible


@pytest.mark.parametrize("title", [
    "Senior Associate, Strategic Finance",
    "BizOps Associate",
    "Strategy & Operations Analyst",
    "FP&A Analyst",
    "StratOps Associate",
])
def test_broadened_discovery_matches_business_titles(stored_job, policy, title):
    job = replace(stored_job, posting=replace(stored_job.posting, title=title))
    decision = evaluate_job(job, policy, cutoff=CUTOFF)
    assert decision.eligible and "biz" in decision.tracks


@pytest.mark.parametrize(("title", "tracks"), [
    ("Senior Analyst", ("biz",)),
    ("Business Analyst", ("da", "biz")),
])
def test_duties_can_add_business_track_with_or_without_a_title_match(stored_job, policy, title, tracks):
    posting = replace(
        stored_job.posting, title=title,
        raw_text="Responsibilities\nBuild financial models for the annual operating plan and unit economics.",
    )
    decision = evaluate_job(replace(stored_job, posting=posting), policy, cutoff=CUTOFF)
    assert decision.eligible and decision.tracks == tracks


@pytest.mark.parametrize(
    ("title", "location", "description", "reason", "tracks"),
    [
        (
            "Applied AI Architect", "San Francisco, CA",
            "About the role\nResponsibilities\nAdvise on MCP server design.\nDesign and run evaluations.",
            "eligible", ("mle",),
        ),
        (
            "Growth Insights Specialist", "Remote, United States",
            " • Analyze customer behavior through cohort analysis.\n• Define event instrumentation.",
            "eligible", ("da",),
        ),
        (
            "Quantitative Researcher", "Fremont, CA",
            "Develop statistical models and estimate treatment effects.",
            "eligible", ("ds",),
        ),
        (
            "Research Architect Intern", "Fremont, CA",
            "Build and evaluate language models.\nDesign model evaluation pipelines.",
            "title_denied", (),
        ),
        (
            "Applied AI Architect", "Albany, NY",
            "Build model serving systems.\nDesign model evaluation pipelines.",
            "eligible", ("mle",),
        ),
        (
            "Account Executive", "Fremont, CA",
            "Our mission is to build language models and improve model evaluation.\n"
            "Responsibilities\nOwn enterprise sales and forecast revenue.\n"
            "Benefits\nDevelop model serving skills at training sessions.",
            "title_mismatch", (),
        ),
    ],
)
def test_description_fallback_is_based_on_duties(stored_job, policy, title, location, description, reason, tracks):
    job = replace(
        stored_job, posting=replace(stored_job.posting, title=title, location=location, raw_text=description),
    )
    decision = evaluate_job(job, policy, cutoff=CUTOFF)
    assert decision.reason == reason
    assert decision.tracks == tracks
    if decision.eligible:
        assert decision.match_source == "description"


@pytest.mark.parametrize(
    ("published", "seen", "reason"),
    [
        ("2026-12-02T11:59:59Z", "2026-12-09T00:00:00Z", "too_old"),
        ("2026-12-02T04:00:00-08:00", "2026-12-09T00:00:00Z", "eligible"),
        ("2026-12-02", "2026-12-09T00:00:00Z", "eligible"),
        ("2026-12-01", "2026-12-09T00:00:00Z", "too_old"),
        (None, "2026-12-02T11:59:59Z", "too_old"),
        (None, "2026-12-02T12:00:00Z", "eligible"),
        ("unavailable", "2026-12-09T00:00:00Z", "eligible"),
    ],
)
def test_max_age_prefers_publication_then_discovery(stored_job, policy, published, seen, reason):
    job = replace(stored_job, posting=replace(stored_job.posting, posted_at=published), first_seen_at=seen)

    assert evaluate_job(job, policy, cutoff=CUTOFF).reason == reason


def test_publication_day_uses_the_configured_local_day_at_the_cutoff(stored_job, policy):
    # December 3 at 06:00 UTC is still December 2 in California.
    cutoff = datetime(2026, 12, 3, 6, tzinfo=UTC)
    job = replace(stored_job, posting=replace(stored_job.posting, posted_at="2026-12-02"))
    assert evaluate_job(job, policy, cutoff=cutoff).eligible


@pytest.mark.parametrize(
    ("location", "description", "expected"),
    [
        ("London, UK | New York City, NY | San Francisco, CA", "", "within_radius"),
        ("New York, NY, San José, California", "", "within_radius"),
        ("SF Bay Area (Hybrid)", "", "uncertain"),
        ("Palo Alto", "", "uncertain"),
        ("Oakland, United States", "", "uncertain"),
        ("San Francisco", "", "within_radius"),
        ("Dublin, CA", "", "within_radius"),
        ("Stockton, CA", "", "within_radius"),
        ("Santa Rosa, CA", "", "outside"),
        ("Sacramento, CA", "", "outside"),
        ("Dublin, Ireland", "", "outside"),
        ("Richmond, VA", "", "outside"),
        ("Remote U.S.; Remote - Canada", "", "us_remote"),
        ("Remote-Friendly, United States", "", "us_remote"),
        ("Remote - Canada", "", "outside"),
        ("Remote US (excluding California)", "", "outside"),
        ("Remote-Friendly (Travel Required) | Canada", "", "outside"),
        ("Vancouver, WA (Remote)", "", "us_remote"),
        ("Portland, OR (Remote) | London, UK", "", "us_remote"),
        ("New York, NY (Hybrid)", "", "outside"),
        ("United States; Canada", "#LI-REMOTE", "us_remote"),
        (None, "This position is fully remote within the United States.", "us_remote"),
        ("London, UK", "We are a remote-first company with offices across the US.", "outside"),
        ("Toronto", "#LI-REMOTE", "outside"),
        ("Remote - North America", "", "uncertain"),
        ("Remote", "", "uncertain"),
        ("California", "", "uncertain"),
        (None, "", "uncertain"),
    ],
)
def test_location_options(location, description, expected):
    assert classify_location(location, description) == expected


def test_uncertain_location_requires_a_qualifying_location_before_triage(stored_job, policy):
    outside = replace(stored_job, posting=replace(stored_job.posting, location="London, UK"))
    unclear = replace(stored_job, posting=replace(stored_job.posting, location="Remote"))

    assert evaluate_job(outside, policy, cutoff=CUTOFF).reason == "outside_location"
    decision = evaluate_job(unclear, policy, cutoff=CUTOFF)
    assert decision.reason == "uncertain_location"
    assert decision.location_status == "uncertain"


def test_default_age_is_30_days_and_legacy_radius_still_works(policy):
    assert policy.max_age_days == 30
    assert policy.radius_miles == 50
    assert classify_location("San Francisco, CA", "", radius_miles=15) == "outside"


@pytest.mark.parametrize(("description", "eligible"), [
    ("Requirements\n5+ years of experience.", True),
    ("Requirements\n5-8 years of experience.", True),
    ("Requirements\n7+ years of experience.", False),
    ("Requirements\n**Seven** YRS in analytics.", False),
    ("Requirements\n6+ ye**ars of experience.", False),
    ("Requirements\n8+ years of experience.", False),
    ("7+ years preferred", True),
    ("Qualifications\n5–7 years of experience in analytics.", True),
    ("Requirements: six or more years of relevant work experience.", False),
    ("Bachelor’s degree and 6 years of relevant experience.", False),
    ("Experience: 5.5 years in analytics.", False),
    ("Salary Range: $100,000–$122,000\nExperience Required: 6+ years", False),
    ("This role requires more than five years of experience.", False),
    ("Requirements\n5 years of experience with teams of over 20 people.", True),
    ("## Minimum qualifications\n6+ years", False),
    ("## Preferred qualifications\n8+ years of experience.\n## Requirements\nUse Python.", True),
    ("Required: 6 years of experience, 8 preferred.", False),
    ("Required: 5 years of experience, preferably 8 years.", True),
    ("We build financial models. Experience evaluating forecasts is a plus.", True),
    ("About the company\n10 years of experience in lending.\nRequirements\nUse SQL.", True),
    ("8 years of experience with a BA or 4 years of experience with an MA.", True),
    ("8 years of experience with a bachelor's or at least 6 years with a master's.", False),
    ("8 years of experience with a B.S. or 4 years with a master's.", True),
    ("Qualifications\n8 years of experience\nOR\nBachelor's and 4 years of experience.", True),
    ("Qualifications\n8 years of experience\nOR\n6 years with a master's.", False),
])
def test_required_experience_limit(stored_job, policy, description, eligible):
    job = replace(stored_job, posting=replace(stored_job.posting, raw_text=description))
    decision = evaluate_job(job, policy, cutoff=CUTOFF)
    assert decision.reason == ("eligible" if eligible else "required_experience_above_limit")


@pytest.mark.parametrize(
    ("url", "fallback", "expected"),
    [
        ("https://job-boards.eu.greenhouse.io/example/jobs/1", None, ("greenhouse", "low")),
        ("https://jobs.eu.lever.co/example/1/apply", None, ("lever", "low")),
        ("https://jobs.ashbyhq.com/example/1/application", None, ("ashby", "low")),
        ("https://example.com/career?gh_jid=1", None, ("greenhouse", "low")),
        ("https://example.com/career?ashby_jid=1", None, ("ashby", "low")),
        ("https://example.com/career/1", "greenhouse", ("greenhouse", "low")),
        ("https://example.wd5.myworkdayjobs.com/roles/1", "lever", ("workday", "high")),
        ("https://wd5.myworkdaysite.com/recruiting/example/1", None, ("workday", "high")),
        ("https://jobs.lever.co.example.com/1", None, ("unknown", "unknown")),
        ("https://example.com/workday/1", None, ("unknown", "unknown")),
    ],
)
def test_ats_effort_uses_url_and_source(url, fallback, expected):
    assert application_effort(url, fallback) == expected


def test_existing_scores_picks_and_feedback_exclude_jobs_from_triage(database, postings, policy):
    assert save_jobs(database, [Job(**posting) for posting in postings]) == 5
    with connect_db(database) as connection:
        connection.execute("UPDATE jobs SET first_seen_at = '2026-12-08T00:00:00Z'")
        connection.execute(
            """
            INSERT INTO job_scores (job_id, model, track, fit, work_alignment, reason, evidence, score_revision)
            VALUES (1, 'fixture-model', 'da', 8, 6, 'Product experiments', '[]', ?)
            """, (SCORE_REVISION,),
        )
        connection.execute("INSERT INTO picks (job_id, pick_date, track, rank) VALUES (2, '2026-12-08', 'da', 1)")
        connection.execute("INSERT INTO feedback (job_id, action) VALUES (3, 'skip')")

    decisions = filter_database(database, policy, now=NOW)

    assert [decision.reason for decision in decisions[:3]] == ["already_seen"] * 3
    assert decisions[4].eligible


def test_repeat_fetch_fills_legacy_publication_date_without_adding_a_job(database, postings, policy):
    job = Job(**postings[0])
    assert save_jobs(database, [job]) == 1
    with connect_db(database) as connection:
        connection.execute("UPDATE jobs SET first_seen_at = '2026-12-08T00:00:00Z'")
    original = filter_database(database, policy, now=NOW)[0]
    assert original.eligible

    assert save_jobs(database, [replace(job, posted_at="2026-10-01T00:00:00Z")]) == 0
    updated, = filter_database(database, policy, now=NOW)
    assert updated.job.id == original.job.id
    assert updated.job.first_seen_at == original.job.first_seen_at
    assert updated.reason == "too_old"


def test_filter_cli_reports_multiple_reasons_and_leaves_database_unchanged(
    database, postings, sample_data, capsys,
):
    example = Job(**postings[0])
    out_of_area = replace(example, location="London, UK", url="https://example.com/jobs/2", dedupe_key="2")
    unrelated = replace(example, title="Account Executive", url="https://example.com/jobs/3", dedupe_key="3")
    assert save_jobs(database, [example, out_of_area, unrelated]) == 3
    original_bytes = database.read_bytes()

    args = ["--data-dir", str(database.parent), "filter", "--config", str(sample_data.parent / "config.yaml")]
    assert main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["scanned"] == 3
    assert report["eligible"] == 1
    assert report["jobs"][0]["effort"] == "low"
    assert report["rejected"] == {"outside_location": 1, "title_mismatch": 1}
    assert main(args) == 0
    output = capsys.readouterr().out
    assert "1 eligible for triage" in output
    assert "Product Analyst [DA]" in output
    assert database.read_bytes() == original_bytes


def test_invalid_title_query_names_the_track(tmp_path, sample_data):
    config = json.loads((sample_data.parent / "config.yaml").read_text())
    config["tracks"]["da"]["title_query"] = '"data analyst" AND ("product analyst"'
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps(config))

    with pytest.raises(ValueError, match="Track da title_query is invalid"):
        load_filter_policy(path)


@pytest.mark.parametrize(("description","gig"), [
    ("Join our platform as an independent contractor to assess AI-generated materials.", True),
    ("You will be a freelancer. Evaluate model outputs for our gardening platform.", True),
    ("This is a freelance project. Help train AI models by writing examples for our platform.", True),
    ("Independent contractors review AI-generated answers submitted through the site.", True),
    ("Freelancers are needed for rating LLM responses on our portal.", True),
    ("We are looking for freelancers to review AI output for the platform.", True),
    ("Employees evaluate model outputs. Our tools are used by freelancers.", False),
    ("You will manage a team of independent contractors who train AI models.", False),
    ("Work as an independent contractor evaluating the quality of AI outputs.", True),
    ("Contract-to-hire position. Evaluate model outputs for the forecasting team.", False),
    ("This is a contract position. Train AI models with labelled training data.", False),
    ("As an employee, review AI-generated materials to ensure accessibility.", False),
    ("As a consultant you will evaluate model outputs for our client.", False),
    ("Independent contractor role. Build forecasting dashboards for manufacturing.", False),
    ("A freelance position to design dashboards measuring AI model performance.", False),
    ("This is not an independent contractor role. Evaluate model outputs.", False),
    ("As a staff analyst, work with freelancers to review AI-generated materials.", False),
    ("We hire independent contractors. You will train staff on our AI platform.", False),
])
def test_freelance_ai_work_requires_both_signals(stored_job, policy, description, gig):
    job = replace(stored_job, posting=replace(stored_job.posting, title="Data Analyst", location="Chicago, IL",
                                              posted_at="2026-12-08", raw_text=description))
    assert not policy.include_freelance_gigs
    result = evaluate_job(job, policy, cutoff=CUTOFF)
    assert result.reason == ("freelance_gig" if gig else "eligible")
    assert evaluate_job(job, replace(policy, include_freelance_gigs=True), cutoff=CUTOFF).eligible


def test_coverage_counts_excluded_freelance_gigs(database, stored_job, sample_data, capsys):
    from jobagent.pipeline.coverage import show_coverage
    job = replace(stored_job.posting, title="Data Analyst", location="Chicago, IL",
                  posted_at=datetime.now(UTC).isoformat(), raw_text="Freelance role. Train AI models on our platform.")
    save_jobs(database, [job])
    show_coverage(database, sample_data.parent / "config.yaml")
    result = capsys.readouterr().out
    assert "freelance_gig) · 1" in result and "0 eligible full postings awaiting a score" in result


@pytest.mark.parametrize("phrase", ["Corporate Development", "Corp-Dev", "M&A", "M & A",
                                    "Mergers and Acquisitions", "Investor Relations"])
def test_deal_title_rule_and_delivered_cache(stored_job, policy, phrase):
    job = replace(stored_job, posting=replace(stored_job.posting, title=f"Business Analyst, {phrase}"))
    with filters.filter_session():
        assert evaluate_job(job, policy, cutoff=CUTOFF).reason == "excluded_title"
        assert evaluate_job(job, policy, cutoff=CUTOFF, delivered=True).eligible
        assert evaluate_job(job, policy, cutoff=CUTOFF).reason == "excluded_title"


@pytest.mark.parametrize("title", [
    "Customer Acquisition", "Data Acquisition", "Talent Acquisition", "User Acquisition",
    "Investor Relationships", "M&Able", "Team & Analytics", "Corporate Developmental",
    *[f"Corporate Development, {phrase}" for phrase in ("analytics", "data", "data science", "data scientist",
                                                       "machine learning", "quantitative", "pricing", "forecasting")],
])
def test_deal_exceptions_and_unrelated_acquisitions(stored_job, policy, title):
    job = replace(stored_job, posting=replace(stored_job.posting, title=f"Business Analyst, {title}"))
    assert evaluate_job(job, policy, cutoff=CUTOFF).eligible


@pytest.mark.parametrize("bad", [None, [], {}, {"terms": []}, {"terms": [], "unless": [], "extra": []},
                                  {"terms": "data", "unless": []}, {"terms": [], "unless": [1]},
                                  {"terms": ["&"], "unless": []}, {"terms": [], "unless": None}])
def test_bad_title_exclusions_stop_run(tmp_path, sample_data, bad):
    config = json.loads((sample_data.parent / "config.yaml").read_text())
    config["selection"]["title_exclusions"] = bad
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="selection.title_exclusions"):
        load_filter_policy(path)


def test_title_coverage_and_optional_setting(database, stored_job, sample_data, capsys):
    from jobagent.pipeline.coverage import show_coverage
    from jobagent.pipeline.triage import scoring_queue
    now = datetime.now(UTC)
    job = replace(stored_job.posting, title="Corporate Development Analyst", posted_at=now.isoformat(),
                  location="Chicago, IL", raw_text="Analyze pricing and data.")
    save_jobs(database, [job])
    path = sample_data.parent / "config.yaml"
    show_coverage(database, path)
    report = capsys.readouterr().out
    assert "excluded_title) · 1" in report and "0 eligible full postings awaiting a score" in report
    config = json.loads(path.read_text())
    del config["selection"]["title_exclusions"]
    custom = database.parent / "local.yaml"
    custom.write_text(json.dumps(config))
    assert any(scoring_queue(database, load_filter_policy(custom), now).values())
    config["selection"]["title_exclusions"] = dict(terms=["corporate"], unless=["development analyst"])
    custom.write_text(json.dumps(config))
    rule = load_filter_policy(custom).title_exclusions
    assert not rule.matches(job.title) and rule.matches("Corporate Development Associate")
