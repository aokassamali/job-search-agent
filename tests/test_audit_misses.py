from datetime import date
import json
import re

import pytest

from jobagent.cli import main
from jobagent.db import SCORE_REVISION, connect_db
from jobagent.pipeline.misses import _mentions, audit_misses


DAY = date(2026, 12, 14)
REQUIREMENT = "Proficiency in SQL and Python is required."
DUTY = "Design and analyze randomized experiments."
POSTING = (f"Requirements\n{REQUIREMENT}\nPreferred Qualifications\nKnowledge of Tableau.\n"
           f"Responsibilities\n{DUTY}")


@pytest.fixture
def add(database):
    with connect_db(database) as db:
        db.execute("""INSERT INTO runs (kind, run_date, status, started_at, finished_at)
                      VALUES ('triage', '2026-12-14', 'succeeded', '2026-12-14T23:30:00Z', '2026-12-15T01:00:00Z')""")

    def score(i, *, fit=5, work=7, track="ds", location="Seattle, WA", model="fixture",
              at="2026-12-15T00:30:00Z", revision=SCORE_REVISION, checks=None):
        if checks is None:
            checks = [
                {"type": "duty", "requirement": DUTY, "support": "partial", "gap": "method", "ids": ["private-id"]},
                {"type": "required", "requirement": REQUIREMENT, "support": "unverified"},
            ]
        with connect_db(database) as db:
            db.execute("""INSERT OR IGNORE INTO jobs (id, source, company, title, location, raw_text, url, dedupe_key)
                          VALUES (?, 'fixture', 'Example', ?, ?, ?, ?, ?)""",
                       (i, f"Analyst {i}", location, POSTING, f"https://example.org/{i}?sensitive", str(i)))
            db.execute("""INSERT INTO job_scores (job_id, model, track, fit, work_alignment, score_revision,
                                                  reason, evidence, assessment, scored_at)
                          VALUES (?, ?, ?, ?, ?, ?, 'private reason', '["private evidence"]', ?, ?)""",
                       (i, model, track, fit, work, revision, json.dumps({"fit_reason": "private", "checks": checks}), at))
    return score


def test_audit_is_offline_read_only_and_excludes_private_fields(database, sample_data, add, capsys):
    add(1)
    add(2, fit=6, checks=[{"type": "required", "requirement": "private invented excerpt",
                          "support": "missing", "gap": "credential"}])
    args = ["--data-dir", str(database.parent), "audit-misses", "--date", DAY.isoformat(),
            "--config", str(sample_data.parent / "config.yaml"), "--profile", str(sample_data / "master_resume.yaml")]
    before = database.read_bytes()
    assert main(args) == 0
    report = capsys.readouterr().out
    assert database.read_bytes() == before
    assert "Fit 5 · 1 total · 1 sampled · 1 with one flagged check (1 partial duty)" in report
    assert "1/2 checks unverified" in report and f"method · duty · partial · {DUTY}" in report
    assert "Required terms · 1/2 in résumé · unmatched sql" in report
    assert "Duties terms · 1/1 in résumé · unmatched none" in report
    assert "credential · required · missing · [excerpt unavailable]" in report
    for hidden in ("private", "sensitive", "Tableau", "example-ml", "Example Research Studio", "evaluation harness"):
        assert hidden not in report


def test_audit_keeps_unverified_out_of_gaps_and_skips_everyday_tools(database, sample_data, add):
    add(1, checks=[
        dict(requirement=REQUIREMENT, type="required", support="unverified", gap="method"),
        dict(requirement="Git and code reviews", type="duty", support="unverified", gap="tool"),
        dict(requirement=DUTY, type="duty", gap="scope"),
    ])
    report = audit_misses(database, sample_data.parent / "config.yaml", DAY, sample_data / "master_resume.yaml")
    assert "1/3 checks unverified" in report and "No individual gap recorded" in report
    assert "method · required" not in report and "tool · duty" not in report and "scope · duty" not in report


def test_sample_uses_market_cutoffs_time_window_and_latest_score_in_window(database, sample_data, add, market_config):
    add(1, fit=6)
    add(1, model="tomorrow", at="2026-12-15T02:00:00Z", fit=9)
    add(2, location="Dallas, TX", work=7)
    add(3, location="Dallas, TX", work=8)
    add(4, at="2026-12-14T01:00:00Z")
    add(5, fit=4)
    add(6, fit=8)
    add(7, revision=SCORE_REVISION - 1)
    add(8, track="other")
    add(9, work=5)
    add(10)
    add(10, model="later", fit=8, at="2026-12-15T00:45:00Z")
    report = audit_misses(database, market_config, DAY, sample_data / "master_resume.yaml")
    assert set(re.findall(r"#(\d+) ·", report)) == {"1", "3"}
    assert "fit 6" in report


def test_blind_review_hides_scores_needs_no_profile_and_keeps_same_sample(database, sample_data, add):
    for i in range(1, 50):
        add(i, fit=6 if i <= 4 else 5)
    args = database, sample_data.parent / "config.yaml", DAY
    report = audit_misses(*args, sample_data / "master_resume.yaml")
    blind = audit_misses(*args, None, blind=True)
    ids = re.findall(r"#(\d+) ·", blind)
    assert ids == re.findall(r"#(\d+) ·", report)
    assert len(set(ids)) == 12 and set("1234") <= set(ids)
    assert blind == audit_misses(*args, None, blind=True)
    assert "https://example.org/" in blind and REQUIREMENT in blind
    assert not any(s in blind.lower() for s in ("fit", "work", "gap", "partial", "unverified", "private"))
    assert "Fit 5 · 45 total · 8 sampled" in report and "45 with unverified checks" in report


def test_no_window_or_empty_band(database, sample_data, add):
    args = database, sample_data.parent / "config.yaml"
    with pytest.raises(ValueError, match="No completed scoring window"):
        audit_misses(*args, date(2026, 12, 1), None)
    assert "0 jobs for review" in audit_misses(*args, DAY, None)


def test_summary_counts_replacements_and_counts_each_gap_once_without_private_data(database, sample_data, add, capsys, market_config):
    add(1, fit=2)
    add(1, fit=6, at="2026-12-15T00:31:00Z", model="second",
        checks=[{"gap": "method", "support": "partial"}, {"gap": "method", "support": "missing"},
                {"gap": "private"}, {"gap": "tool", "support": "unverified"}])
    add(2, track="other")
    add(3, fit=9, work=7, location="Dallas, TX")
    add(4, fit=8, work=8, location="Dallas, TX")
    add(5, fit=8, at="2026-12-15T01:30:00Z")
    add(6)
    with connect_db(database) as db:
        db.execute("UPDATE job_scores SET assessment=json_set(assessment, '$.criteria_version', 2) WHERE job_id=4")
        db.execute("UPDATE runs SET counts=?", (json.dumps({"deferred_scores": {"42": "private"}}),))
        db.execute("""INSERT INTO runs (kind, run_date, status, started_at, finished_at, counts)
                      VALUES ('fallback', '2026-12-14', 'succeeded', '2026-12-14T23:00:00Z', '2026-12-14T23:25:00Z', ?)""",
                   (json.dumps({"providers": {"freehire": {"requests": 8, "imported": 3, "error": "private"}}}),))
    before = database.read_bytes()
    assert main(["--data-dir", str(database.parent), "audit-misses", "--date", DAY.isoformat(),
                 "--config", str(market_config), "--summary"]) == 0
    output = capsys.readouterr().out
    assert "5 saved scores" in output and "criteria versions {1: 4, 2: 1}" in output
    assert "Other track 1 · below work 1 · cleared work 3 · cleared both 1" in output
    assert "{5: 1, 6: 1, 8: 1}" in output and "{'method': 2}" in output
    assert "one flagged check · 1 (partial duty only · 1)" in output
    assert "FreeHire 8 requests, 3 added" in output and "Deferred scoring · 1" in output
    assert not any(x in output for x in ("private", "sensitive", "Analyst", "Proficiency"))
    assert database.read_bytes() == before


def test_lexical_signal_counts_distinct_mentions_only():
    assert _mentions("NoSQL, JavaScript, R&D, SASs, PySpark") == set()
    assert _mentions("Power BI and PowerBI, SQL or R, randomized trials and A/B tests") == {
        "powerbi", "sql", "r", "experiment",
    }


@pytest.mark.parametrize("status,reason,checked,expected", [
    ("unverified", "HTTP 403", "2026-12-15T00:55:00Z", "last link check unverified (HTTP 403)"),
    ("closed", "application destination explicitly closed", "2026-12-15T00:55:00Z",
     "last link check closed (application destination explicitly closed)"),
    ("unverified", "private", "2026-12-15T00:55:00Z", "last link check unverified"),
    ("active", "private", "2026-12-15T00:55:00Z", "active, no pick recorded"),
    ("closed", "private", "2026-12-16T00:30:00Z", "link checked again after this run"),
])
def test_score_pass_explains_cached_outcome_without_rechecking_or_leaking_text(
    database, sample_data, add, capsys, monkeypatch, status, reason, checked, expected,
):
    add(1, fit=8)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET title='Data Scientist'")
        db.execute("""INSERT INTO job_availability
                      SELECT id,url,?,?,url,strftime('%s',?),strftime('%s',?)+3600,NULL FROM jobs""",
                   (status, reason, checked, checked))
    monkeypatch.setattr("jobagent.pipeline.availability.probe", lambda *args: pytest.fail("network access"))
    args = ["--data-dir", str(database.parent), "audit-misses", "--date", DAY.isoformat(),
            "--config", str(sample_data.parent / "config.yaml"), "--summary"]
    before = database.read_bytes()
    assert main(args) == 0
    text = capsys.readouterr().out
    assert f"#1 · {expected}" in text and "private" not in text and "sensitive" not in text
    assert database.read_bytes() == before


def test_hybrid_audit_distinguishes_actual_saved_revision_from_first_pass(database, sample_data, add, capsys):
    add(1, fit=8)
    add(2, fit=6)
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET title='Data Scientist'")
        db.execute("UPDATE job_scores SET assessment=?", (json.dumps({
            "criteria_version": 3, "previous": {"fit": 6},
            "components": {"second_look": True, "initial_fit": 8}}),))
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=2", (json.dumps({
            "criteria_version": 3, "components": {"second_look": False, "initial_fit": 8}}),))
    assert main(["--data-dir", str(database.parent), "audit-misses", "--date", DAY.isoformat(),
                 "--config", str(sample_data.parent / "config.yaml"), "--summary"]) == 0
    text = capsys.readouterr().out
    assert "Second reviews 1 · crossed fit cutoff upward 1 · downward 1" in text
    assert "#1 · no matching link check on file" in text


def test_recheck_summary_includes_local_evening_after_run_without_replaying(database, sample_data, add, capsys, monkeypatch, market_config):
    add(1, fit=8)
    # The job was rescored after the scheduled window, on the same Pacific day.
    for i in range(2, 20):
        add(i, revision=5, at="2026-12-15T07:59:59.999Z", fit=8 if i <= 3 else 6,
            work=7, location="Dallas, TX" if i == 3 else "Seattle, WA")
    add(20, at="2026-12-15T08:00:00Z", fit=9)
    add(21, at="2026-12-15T07:30:00Z", fit=8)
    add(2, revision=5, at="2026-12-15T05:00:00Z", fit=5, model="earlier")
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET title='Data Scientist'")
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id BETWEEN 2 AND 20", (json.dumps({
            "criteria_version": 3, "previous": {"fit": 6, "work_alignment": 8},
            "components": {"decision": "blended", "second_look": True}}),))
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=21", (json.dumps({
            "criteria_version": 3, "components": {"initial_fit": 6}}),))
        db.execute("UPDATE job_scores SET assessment=json_set(assessment,'$.components.decision','private') WHERE job_id=4")
    monkeypatch.setattr("jobagent.pipeline.availability.probe", lambda *args: pytest.fail("network access"))
    before = database.read_bytes()
    assert main(["--data-dir", str(database.parent), "audit-misses", "--date", DAY.isoformat(),
                 "--config", str(market_config), "--summary"]) == 0
    report = capsys.readouterr().out
    assert "1 saved scores in run window" in report
    assert "18 saved hybrid rechecks" in report
    assert "6 → 6 (16) · 6 → 8 (2)" in report
    assert "Second reviews 18 · blended 17 · other 1" in report
    assert "Outside track or below work 1 · missed fit only 16 · cleared both 1 · #2 (work 7, fit 8)" in report
    assert all(hidden not in report for hidden in ("private", "sensitive", "example.org", "Data Scientist", "#20", "#21"))
    assert database.read_bytes() == before


def test_recheck_limits_are_versioned_and_never_echo_untrusted_text(database, sample_data, add, capsys):
    add(1, revision=5)
    add(2, revision=5)
    with connect_db(database) as db:
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=1", (json.dumps({
            "criteria_version": 3, "previous": {"fit": 6}, "components": {"decision": "limited"},
            "checks": [{"type": "required", "gap": "tool", "support": "missing"},
                       {"type": "private", "gap": "scope", "support": "partial"},
                       {"type": "required", "gap": "ownership", "support": "unverified"}],
        }),))
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=2", (json.dumps({
            "criteria_version": 4, "previous": {"fit": 6}, "components": {
                "decision": "limited", "limits": ["specialist tenure", "specialist tenure", "private"]},
        }),))
    assert main(["--data-dir", str(database.parent), "audit-misses", "--date", DAY.isoformat(),
                 "--config", str(sample_data.parent / "config.yaml"), "--summary"]) == 0
    output = capsys.readouterr().out
    assert "criteria versions {3: 1, 4: 1}" in output
    assert "specialist tenure 1 · v3 flagged required tool 1" in output
    assert "flagged required ownership" not in output
    assert "private" not in output


def test_historical_recheck_day_ends_at_local_midnight(database, sample_data, add):
    from jobagent.pipeline.misses import recheck_summary

    for i in range(1, 20):
        add(i, revision=5, fit=5 if i == 18 else 6, at="2026-12-15T08:01:00Z" if i == 19 else "2026-12-15T07:59:00Z")
        with connect_db(database) as db:
            db.execute("UPDATE job_scores SET assessment=? WHERE job_id=?", (json.dumps({
                "criteria_version": 3 if i < 17 else 4, "previous": {"fit": 6},
                "components": {"decision": "limited", "second_look": i == 1}
            }), i))
    config = sample_data.parent / "config.yaml"
    day = recheck_summary(database, config, DAY)
    assert "18 saved hybrid rechecks" in day
    assert "v4 · 2 jobs · second reviews 0 · blended 0 · fit up 0 · fit down 1 · cleared both 0" in day
    assert "v3 · 16 jobs · second reviews 1 · blended 0" in day


def test_daily_decisions_separate_unscored_evidence_from_blends_for_work_passes(database, sample_data, add, capsys):
    for i, rule in enumerate(("limited", "blended", "semantic", "private string", "limited", "blended"), 1):
        add(i, fit=6, work=5 if i == 5 else 7, track="other" if i == 6 else "da")
        with connect_db(database) as db:
            db.execute("UPDATE job_scores SET assessment=? WHERE job_id=?", (json.dumps({
                "criteria_version": 5, "components": {"decision": rule, "fact_search": i in {2, 5, 6}},
            }), i))
    assert main(["--data-dir", str(database.parent), "audit-misses", "--date", DAY.isoformat(), "--summary",
                 "--config", str(sample_data.parent / "config.yaml")]) == 0
    text = capsys.readouterr().out
    assert "4 work passes with hybrid scoring" in text
    assert "blended 1 · evidence only 1 · limited 1" in text
    assert "other 1 · targeted fact searches 1" in text and "private string" not in text


def test_recent_review_uses_current_shortfall_not_one_day_and_makes_no_calls(database, sample_data, add, monkeypatch, capsys, market_config):
    from datetime import UTC, datetime, timedelta
    from jobagent.pipeline.misses import recent_misses
    from jobagent.pipeline.selection import select_daily

    now = datetime.now(UTC)
    config = market_config
    for i in range(1, 12):
        add(i, fit=5 if i == 7 else 6, work=7,
            location="Dallas, TX" if i == 3 else "Seattle, WA",
            at=(now - timedelta(days=i if i != 4 else 18)).isoformat())
    with connect_db(database) as db:
        db.execute("UPDATE jobs SET title='Data Analyst ' || id")
        db.execute("UPDATE jobs SET posted_at=? WHERE id=2", ((now - timedelta(days=3)).isoformat(),))
        db.execute("UPDATE jobs SET posted_at=? WHERE id=6", ((now - timedelta(days=60)).isoformat(),))
        db.execute("INSERT INTO feedback(job_id,action) VALUES(5,'applied'),(9,'skip')")
        db.execute("UPDATE jobs SET expires_at=? WHERE id=8", (int(now.timestamp())-1,))
        db.execute("INSERT INTO job_availability SELECT id,url,'unverified','private',url,?,?,NULL FROM jobs WHERE id=10",
                   (now.timestamp(), now.timestamp()+600))
        db.execute("UPDATE job_scores SET assessment=? WHERE job_id=11", (json.dumps({
            "checks": [{"requirement": "untrusted text", "gap": "tool", "type": "required"}],
            "components": {"limits": ["required tool", "private text"]}}),))
    monkeypatch.setattr("jobagent.pipeline.availability.probe", lambda *a: pytest.fail("network access"))
    monkeypatch.setattr("jobagent.pipeline.misses.load_profile", lambda *a: pytest.fail("profile access"))
    total = select_daily(database, config, set(), now=now).shortfall.one_below_fit
    before = database.read_bytes()
    report = recent_misses(database, config, now=now)
    assert f"{total} at fit 6/10" in report and total == 3
    assert set(re.findall(r"#(\d+) ·", report)) == {"1", "2", "11"}
    # A real posting date outranks a more recently imported undated role.
    assert report.index("#2 ·") < report.index("#1 ·")
    assert DUTY in report and "required tool" not in report and "No reliable gap recorded" in report
    assert "untrusted text" not in report and "private" not in report
    assert main(["--data-dir", str(database.parent), "audit-misses", "--recent", "--config", str(config)]) == 0
    assert report in capsys.readouterr().out
    assert database.read_bytes() == before
