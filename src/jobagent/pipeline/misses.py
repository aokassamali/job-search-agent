"""Inspect near misses from a scheduled scoring window without rerunning any stage."""

from collections import Counter
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import re
import sqlite3

from jobagent.db import SCORE_REVISION, StoredJob, check_schema, connect_db
from jobagent.pipeline.freshness import Inventory
from jobagent.pipeline.filters import evaluate_job, load_filter_policy
from jobagent.pipeline.gaps import GAPS, finished_gaps, fit_limits, gap_description, public_text, unfinished_check
from jobagent.pipeline.matching import Requirements, terms
from jobagent.pipeline.normalize import Job, display_label
from jobagent.pipeline.qualifications import CRITERIA_VERSION, HYBRID_VERSION, documented_years
from jobagent.pipeline.selection import _SCORED_JOBS, _rank_key, _work_floor, selection_pool, selection_rules
from jobagent.pipeline.triage import load_profile


# Filter *before* choosing a model's latest result. A later night can have another model's score.
_SCORES = """
    WITH scored AS (
        SELECT job_id, track, fit, work_alignment, assessment, years_required,
               row_number() OVER (PARTITION BY job_id ORDER BY julianday(scored_at) DESC, rowid DESC) AS n
        FROM job_scores
        WHERE score_revision = ? AND work_alignment IS NOT NULL AND julianday(scored_at) BETWEEN ? AND ?
    )
    SELECT j.*, s.fit, s.work_alignment, s.assessment, s.track, s.years_required,
           c.status AS site_status, c.checked_at AS site_checked, a.status AS link_status, a.reason AS link_reason, a.checked_at, a.retry_after,
           coalesce(p.pick_date,sp.pick_date) AS pick_date,
           coalesce(p.delivered_at,sp.delivered_at) IS NOT NULL AS delivered,
           EXISTS(SELECT 1 FROM feedback f WHERE f.job_id=j.id) AS feedback,
           (? - 2440587.5) * 86400 AS window_end
    FROM scored s JOIN jobs j ON j.id = s.job_id
    LEFT JOIN company_checks c ON c.job_id=j.id AND c.url=j.url
    LEFT JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
    LEFT JOIN picks p ON p.job_id=j.id
    LEFT JOIN stretch_picks sp ON sp.job_id=j.id
    WHERE s.n = 1
"""
# Count distinct mentions, never individual requirements. A posting can give alternatives.
_TOOLS = re.compile(
    r"\b(?:SQL|Python|Tableau|Power[ -]?BI|Looker|Excel|SAS|Spark|Snowflake|dbt|Airflow|"
    r"PyTorch|TensorFlow|BigQuery|Databricks|AWS|Azure|GCP|Scala|Java)\b", re.I,
)
_METHODS = {"experiment", "causal", "optimization", "forecast", "pipeline", "evaluate", "statistics", "econometrics"}


def _mentions(text):
    names = {re.sub(r"[ -]", "", name.lower()) for name in _TOOLS.findall(text)}
    if re.search(r"(?<![&\w])R\b(?!\s*&)", text):
        names.add("r")
    return names | (_METHODS & terms(text).keys())


def _window(db_path, day, fit_scores=None):
    with connect_db(db_path, read_only=True) as db:
        check_schema(db)
        db.row_factory = sqlite3.Row
        start, end = db.execute("""
            SELECT min(julianday(started_at)), max(julianday(finished_at)) FROM runs
            WHERE run_date = ? AND kind IN ('local', 'fallback', 'triage', 'post')
        """, (day.isoformat(),)).fetchone()
        if start is None or end is None:
            raise ValueError(f"No completed scoring window for {day}.")
        query = _SCORES
        if fit_scores is not None:
            query += " AND s.track <> 'other' AND s.fit IN (?, ?)"
        inventory = Inventory(db)
        for row in db.execute(query, (SCORE_REVISION, start, end, end, *(fit_scores or ()))):
            yield inventory.dated(row)


def link_summary(status, reason, site=None):
    """Keep provider text, redirected URLs and query parameters out of diagnostics."""
    if site == "not_listed":
        return "Not listed on the company's site"
    safe = reason in {
        "access challenge", "no job-specific acceptance signal", "ATS record unconfirmed",
        "application destination explicitly closed", "destination could not be verified",
        "no unique employer application destination", "posting deadline passed",
        "redirect or link to general careers page", "Himalayas marked the listing closed",
        "Himalayas listing unconfirmed", "Himalayas posting changed", "Himalayas reports open",
    } or re.fullmatch(r"(?:job destination )?HTTP \d{3}", reason or "")
    return f"last link check {status}" + (f" ({reason})" if safe else "")


def company_misses(db_path, day=None, reported=()):
    with connect_db(db_path, read_only=True) as db:
        date = day.isoformat() if day else None
        for job_id, in db.execute("""SELECT c.job_id FROM company_checks c JOIN jobs j
            ON j.id=c.job_id AND j.url=c.url WHERE (? IS NULL OR c.day=?) AND c.status='not_listed'
            ORDER BY c.checked_at DESC,c.job_id""", (date, date)):
            if job_id not in reported:
                yield f"#{job_id} · {link_summary(None, None, 'not_listed')}"


def _outcome(row, policy, day):
    """The availability table retains one check per URL. Never backdate a later check."""
    if row["pick_date"] == day.isoformat():
        return "delivery recorded" if row["delivered"] else "reserved without a delivery receipt"
    if row["pick_date"] and row["pick_date"] < day.isoformat():
        return "previous pick"
    if row["feedback"]:
        return "feedback on file"
    end = row["window_end"]
    if row["checked_at"] and row["checked_at"] > end + .001:
        return "link checked again after this run"
    job = Job(**{f.name: row[f.name] for f in fields(Job)})
    decision = evaluate_job(StoredJob(row["id"], job, row["first_seen_at"], False), policy,
                            cutoff=datetime.fromtimestamp(end, UTC) - timedelta(days=policy.max_age_days),
                            scored_years=row["years_required"])
    if not decision.eligible:
        return f"stored posting fails {decision.reason}"
    if row["site_checked"] and row["site_checked"] <= end + .001:
        if row["site_status"] == "not_listed":
            return link_summary(row["link_status"], row["link_reason"], row["site_status"])
        if row["site_status"] == "confirmed":
            return "confirmed on the company's site, no pick recorded for this run"
    if row["link_status"] in {"unverified", "closed"}:
        return link_summary(row["link_status"], row["link_reason"])
    if row["link_status"] == "active":
        return "active check expired" if row["retry_after"] <= end else "active, no pick recorded for this run"
    return "no matching link check on file"


def _limit_line(limits):
    return "Fit limits (jobs, can overlap) · " + " · ".join(f"{k} {v}" for k, v in sorted(limits.items()))


def recheck_summary(db_path, config, day=None):
    """Read old Qwen recheck records only. Nemotron never overwrites those rows."""
    policy, rules = load_filter_policy(config, db_path), selection_rules(config)
    day = day or datetime.now(policy.timezone).date()
    start = datetime.combine(day, datetime.min.time(), tzinfo=policy.timezone)
    end = start + timedelta(days=1)
    with connect_db(db_path, read_only=True) as db:
        check_schema(db)
        db.row_factory = sqlite3.Row
        rows = db.execute(_SCORED_JOBS + """
            WHERE julianday(score.scored_at) >= julianday(:start) AND julianday(score.scored_at) < julianday(:end)
              AND json_extract(score.assessment, '$.criteria_version') BETWEEN :first AND :version
              AND json_type(score.assessment, '$.previous.fit') = 'integer'
            ORDER BY jobs.id
        """, dict(revision=5, first=HYBRID_VERSION, version=CRITERIA_VERSION,
                  start=start.isoformat(), end=end.isoformat())).fetchall()
    if not rows:
        return ""
    changes, decisions, versions, limits = Counter(), Counter(), Counter(), Counter()
    by_version = {}
    passes = []
    low_work = low_fit = reviews = searches = 0
    tracks = {t.name for t in policy.tracks}
    for row in rows:
        data = json.loads(row["assessment"])
        parts = data.get("components", {})
        version = data["criteria_version"]
        versions[version] += 1
        cohort = by_version.setdefault(version, Counter())
        cohort["reviews"] += bool(parts.get("second_look"))
        cohort["blended"] += parts.get("decision") == "blended"
        cohort["raised"] += row["fit"] > data["previous"]["fit"]
        cohort["lowered"] += row["fit"] < data["previous"]["fit"]
        limits.update(fit_limits(data))
        changes[data["previous"]["fit"], row["fit"]] += 1
        reviews += bool(parts.get("second_look"))
        searches += bool(parts.get("fact_search"))
        rule = parts.get("decision")
        decisions[rule if rule in {"blended", "semantic", "unresolved", "limited", "incomplete"} else "other"] += 1
        if row["track"] not in tracks or row["work_alignment"] < _work_floor(row, policy, rules):
            low_work += 1
        elif row["fit"] < rules.fit:
            low_fit += 1
        else:
            passes.append(f"#{row['id']} (work {row['work_alignment']}, fit {row['fit']})")
            cohort["passed"] += 1
    heading = f"{day} · historical Qwen · {len(rows)} saved hybrid rechecks on this local date"
    decisions.setdefault("blended", 0)
    return "\n".join([
        f"{heading} · criteria versions {dict(sorted(versions.items()))} · targeted fact searches {searches}",
        *[f"v{v} · {versions[v]} jobs · second reviews {c['reviews']} · blended {c['blended']} · "
          f"fit up {c['raised']} · fit down {c['lowered']} · cleared both {c['passed']}"
          for v, c in sorted(by_version.items(), reverse=True) if len(versions) > 1],
        "Fit changes · " + " · ".join(f"{old} → {new} ({n})" for (old, new), n in sorted(changes.items())),
        f"Second reviews {reviews} · " + " · ".join(f"{k} {v}" for k, v in sorted(decisions.items())),
        *([_limit_line(limits)] if limits else []),
        f"Outside track or below work {low_work} · missed fit only {low_fit} · cleared both {len(passes)}"
        + (" · " + ", ".join(passes) if passes else ""),
    ])


def miss_summary(db_path, config, day):
    """Inspect scores still present in the run window, including replacement scores."""
    policy, rules = load_filter_policy(config, db_path), selection_rules(config)
    versions, fit, gaps, limits = Counter(), Counter(), Counter(), Counter()
    passes = []
    reviewed = moved_up = moved_down = 0
    work_decisions = Counter()
    searches = 0
    native = blocked = pending = 0
    other = low_work = both = single = partial_duty = 0
    reported = set()
    for row in _window(db_path, day):
        assessment = json.loads(row["assessment"])
        version = assessment.get("criteria_version", 1)
        version = version if type(version) is int else 0
        if assessment.get("scorer"):
            native += 1
            pending += "checks" not in assessment
            if assessment.get("credential_block"):
                blocked += 1
                continue
        else:
            versions[version] += 1
        components = assessment.get("components", {})
        if components:
            reviewed += bool(components.get("second_look"))
            old = assessment.get("previous", {}).get("fit", components.get("initial_fit", row["fit"]))
            moved_up += old < rules.fit <= row["fit"]
            moved_down += old >= rules.fit > row["fit"]
        if row["track"] == "other":
            other += 1
        elif row["work_alignment"] < _work_floor(row, policy, rules):
            low_work += 1
        else:
            fit[row["fit"]] += 1
            if version >= HYBRID_VERSION:
                searches += bool(components.get("fact_search"))
                decision = components.get("decision")
                work_decisions[decision if decision in {"blended", "semantic", "limited",
                                                        "incomplete", "unresolved"} else "other"] += 1
            if row["fit"] >= rules.fit:
                both += 1
                passes.append(f"#{row['id']} · {_outcome(row, policy, day)}")
                reported.add(row["id"])
            else:
                # Multiple checks on one posting can cite the same gap.
                limits.update(fit_limits(assessment))
                flags = finished_gaps(assessment)
                if len(flags) == 1:
                    single += 1
                    partial_duty += flags[0].get("type") == "duty" and flags[0].get("support") == "partial"
                gaps.update({c["gap"] for c in flags if c["gap"] in GAPS})
    # A previously scored job can reach verification for the first time today.
    passes.extend(company_misses(db_path, day, reported))
    return "\n".join([
        f"{day} · {versions.total()+native} saved scores in run window"
        + (f" · criteria versions {dict(sorted(versions.items()))}" if versions else ""),
        *([f"Nemotron {native} · credential blocks {blocked}" + (f" · without notes {pending}" if policy.notes == "model" else "")] if native else []),
        f"Other track {other} · below work {low_work} · cleared work {fit.total()} · cleared both {both}",
        f"Fit among work passes (need {rules.fit}/10) · {dict(sorted(fit.items()))}",
        *([f"Fit decisions on {work_decisions.total()} work passes with hybrid scoring · "
           f"blended {work_decisions['blended']} · evidence only {work_decisions['semantic']} · "
           f"limited {work_decisions['limited']} · incomplete {work_decisions['incomplete']} · "
           f"unresolved {work_decisions['unresolved']} · other {work_decisions['other']} · "
           f"targeted fact searches {searches}"] if work_decisions else []),
        f"Jobs per gap among fit-only misses (can overlap) · {dict(sorted(gaps.items()))}",
        f"Fit-only misses with one flagged check · {single} (partial duty only · {partial_duty})",
        *([f"Second reviews {reviewed} · crossed fit cutoff upward {moved_up} · downward {moved_down}"]
          if any(v >= HYBRID_VERSION for v in versions) else []),
        *([_limit_line(limits)] if limits else []),
        *passes,
    ])


def _sample(db_path, config, day, per_fit):
    policy, rules = load_filter_policy(config, db_path), selection_rules(config)
    bands = {score: [] for score in (rules.fit - 1, rules.fit - 2) if score > 0}
    for row in _window(db_path, day, (rules.fit - 1, rules.fit - 2)):
        if not json.loads(row["assessment"]).get("credential_block") and row["work_alignment"] >= _work_floor(row, policy, rules):
            bands[row["fit"]].append(row)

    def order(row):
        return sha256(f"{day}:{row['id']}".encode()).digest()

    sample = [row for rows in bands.values() for row in sorted(rows, key=order)[:per_fit]]
    # Mix groups independently of the draw, so position gives no hint about the score.
    return bands, sorted(sample, key=lambda row: sha256(b"review" + order(row)).digest())


def _summary(fit, rows, limit):
    counts = Counter()
    for row in rows:
        assessment = json.loads(row["assessment"])
        checks = assessment.get("checks", [])
        gaps = finished_gaps(assessment)
        if any(unfinished_check(c) for c in checks):
            counts["unverified"] += 1
        if len(gaps) == 1:
            counts["single"] += 1
            if gaps[0]["type"] == "duty" and gaps[0]["support"] == "partial":
                counts["partial_duty"] += 1
        elif gaps:
            counts["multiple"] += 1
    return (f"Fit {fit} · {len(rows)} total · {min(limit, len(rows))} sampled · "
            f"{counts['single']} with one flagged check ({counts['partial_duty']} partial duty) · "
            f"{counts['multiple']} with multiple · {len(rows)-counts['single']-counts['multiple']} without flags · "
            f"{counts['unverified']} with unverified checks")


def recent_misses(db_path, config, *, now=None):
    """Inspect exactly the one-point misses counted by selection, without probing any link."""
    policy, rules = load_filter_policy(config, db_path), selection_rules(config)
    current = now or datetime.now(UTC)
    rows = []
    with connect_db(db_path, read_only=True) as db:
        check_schema(db)
        selection_pool(db, policy, rules, current, near_misses=rows)
    lines = [f"Recent unshown · {len(rows)} at fit {rules.fit - 1}/10 · work threshold met · links not checked"]
    for row in sorted(rows, key=lambda r: _rank_key(r, set(), current, policy)):
        place = policy.display_location(row["location"], row["raw_text"], row["work_mode"])
        lines.append(f"#{row['id']} · {public_text(display_label(row['company']), 80)} · {public_text(display_label(row['title']), 120)} · "
                     f"work {row['work_alignment']}/10 · {public_text(place or 'Location unspecified', 90)}")
        lines.append("  " + (gap_description(row) or "No reliable gap recorded. Review needed."))
        lines.append("  " + public_text(row["url"], 2048))
    return "\n".join(lines)


def audit_misses(db_path, config, day, profile_path, *, per_fit=8, blind=False):
    mode = load_filter_policy(config, db_path).notes
    bands, sample = _sample(db_path, config, day, per_fit)
    result = [f"{day} · {len(sample)} jobs for review"]
    if not blind:
        result.extend(_summary(fit, rows, per_fit) for fit, rows in bands.items())
        if sample:
            profile = load_profile(profile_path)
            years = profile.professional_experience_years
            dated = documented_years([(v, profile.origins[k]) for k, v in profile.facts.items()])
            result.append(f"Current profile · {dated:.2f} years from dates" if years is None
                          else f"Current profile · {years:g} years from profile field")
            resume = set().union(*(_mentions(v) for v in profile.facts.values()))
            result.append("Term overlap counts mentions only. Flagged checks are the agent's assessments.")
    for row in sample:
        plan = Requirements.extract(row["raw_text"])
        result.append(f"\n#{row['id']} · {public_text(display_label(row['company']), 80)} · {public_text(display_label(row['title']), 120)}")
        if blind:
            result.append(public_text(row["url"], 2048))
            result.extend("  " + public_text(line, 300) for line in plan.choices.values())
            continue
        assessment = json.loads(row["assessment"])
        checks = assessment.get("checks", [])
        pending = sum(unfinished_check(c) for c in checks)
        status = f"{pending}/{len(checks)} checks unverified"
        if assessment.get("scorer") and "checks" not in assessment:
            status = "No notes prepared" if mode == "model" else "Rules on Today"
        result.append(f"  Work {row['work_alignment']} · fit {row['fit']} · {status}")
        for section, lines in (("Required", plan.required), ("Duties", plan.duties.splitlines())):
            names = set().union(*(_mentions(line) for line in lines))
            if names:
                result.append(f"  {section} terms · {len(names & resume)}/{len(names)} in résumé · "
                              f"unmatched {', '.join(sorted(names - resume)) or 'none'}")
        posting = " ".join(row["raw_text"].split())
        gaps = finished_gaps(assessment)
        for check in gaps:
            line = " ".join(check["requirement"].split())
            quote = public_text(line) if line and line in posting else "[excerpt unavailable]"
            result.append(f"  {check['gap']} · {check['type']} · {check['support']} · {quote}")
        if not gaps and checks:
            result.append("  No individual gap recorded. Check for an uncovered requirement.")
            result.extend("  " + public_text(line) for line in plan.required[:2])
    return "\n".join(result)
