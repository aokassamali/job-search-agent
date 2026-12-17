"""Observed pay-period errors, workplace labels and qualification alternatives."""
from datetime import UTC, datetime

import pytest

from jobagent.db import connect_db, save_jobs, save_job_score
from jobagent.pipeline.descriptions import experience_requirement, experience_requirements
from jobagent.pipeline.pay import Band, annual_band, assess_salary, encode_bands
from jobagent.pipeline.selection import select_daily
from jobagent.sources.pilot_feeds import freehire_record


def listing():
    return freehire_record({
        "public_slug": "sales-example", "company": "Example", "title": "Data Analyst",
        "source": "greenhouse", "location": "San Francisco, CA; Boston, MA - Remote",
        "apply_url": "https://freehire.me/api/v1/go/sales-example?src=web",
        "posted_at": "2026-12-16T15:00:00Z",
        "description": ("Analyze business performance and improve processes.<br>"
                        "For hourly employees, vacation accrues based on hours worked.<br>"
                        "National base pay range in the United States.<br>$88,400 - $130,000 USD"),
        "salary": {"min": 88400, "max": 130000, "period": "hour", "currency": "USD"},
    }).job


def test_hourly_unit_error_rechecks_posting_and_legacy_rows():
    job = listing()
    previous = encode_bands([Band(183872000, 270400000, hourly=True)])
    for value in (previous, job.salary_bands):
        assert assess_salary(value, job.raw_text, 80000, ()) == (
            "eligible", "$88,400–$130,000 USD annual base")
    assert assess_salary(previous, "", 80000, ())[1].endswith("unverified")
    assert assess_salary(previous, "Salary: $50k - $60k", 80000, ())[0] == "salary_below_floor"
    assert assess_salary(previous, "Hourly pay: $88,400 to $130,000 per hour", 80000, ())[1].endswith("unverified")
    assert annual_band(75, 100, "USD", "hourly") == Band(156000, 208000, hourly=True)
    assert annual_band(75000, 100000, "USD", "hourly") is None


def test_discord_pick_does_not_append_inferred_onsite_to_remote_label(database, sample_data):
    job = listing()
    save_jobs(database, [job])
    with connect_db(database) as db:
        job_id, = db.execute("SELECT id FROM jobs").fetchone()
    save_job_score(database, job_id, "mock", dict(
        fit=8, work_alignment=8, years_required=None, work_mode="onsite", track="da",
        reason="Work: Analyze. Fit: The qualification check passed.", evidence=["Analyze"], flags=[],
    ))
    with connect_db(database) as db:
        db.execute("UPDATE job_scores SET scored_at='2026-12-16T15:01:00Z'")
    now = datetime(2026, 12, 17, 12, tzinfo=UTC)
    pick, = select_daily(database, sample_data.parent / "config.yaml", set(), now=now).picks
    assert pick.work_mode is None
    assert "Remote" in pick.location and "88,400" in pick.pay_label
    assert "Only one criterion" in pick.reason and pick.fit == 8


@pytest.mark.parametrize("alternate", [
    "Six years of relevant experience in lieu of a bachelor's degree.",
    "6 years of experience required for applicants without a degree.",
    "6 years of experience accepted as a substitute for a four-year degree.",
])
def test_degree_substitute_is_not_an_additional_tenure_requirement(alternate):
    text = "Qualifications\nBachelor's degree.\n" + alternate + "\n3 years in consulting."
    assert experience_requirement(text)[0] == 3
    assert [n for n, _ in experience_requirements(text, degree=1)] == [3]
    assert [n for n, _ in experience_requirements(text, degree=0)] == [6, 3]
    assert next(experience_requirements("6 years of experience required.", degree=1))[0] == 6
    masters = "6 years of experience in lieu of a master's degree."
    assert next(experience_requirements(masters, degree=1))[0] == 6
