"""Replay a saved digest locally without modifying scores, reservations or Discord."""

from collections import defaultdict
from dataclasses import fields, replace
from datetime import datetime, time, timedelta
import json
import sqlite3

import httpx

from jobagent.db import SCORE_REVISION, StoredJob, connect_db, stage_lock
from jobagent.pipeline import availability
from jobagent.pipeline.filters import TitleExclusions, evaluate_job, load_filter_policy
from jobagent.pipeline.matching import evidence_counts
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import selection_rules
from jobagent.pipeline.triage import _load_settings, _read_rubric, load_profile
from jobagent.pipeline.qwen_research import _score_job
from jobagent.providers.local import LocalModel, LocalModelError
from jobagent.providers.server import model_server


def audit_summary(report):
    """An allowlist for troubleshooting without disclosing job or candidate text."""
    def scores(score):
        return {k: score[k] for k in ("work_alignment", "fit", "match", "credential_block") if k in score}

    def run(result):
        stages = result.get("stages", [])
        score = result.get("replay") or {}
        assessment = score.get("assessment", score)
        checks = assessment.get("checks", [])
        parts = assessment.get("components", {})
        fit_inputs = {k: parts[k] for k in ("classical", "semantic", "classical_weight", "matched",
                                           "targets", "initial_fit", "second_look", "fact_search", "scope_bonus")
                      if type(parts.get(k)) in (int, float, bool)}
        return {
            **scores(score),
            **({"fit_inputs": fit_inputs} if fit_inputs else {}),
            **({"evidence_counts": evidence_counts(checks)} if checks else {}),
            **{k: result[k] for k in ("model_calls", "inference_ms", "reasoning_observed",
                                      "failed_stage", "mode_warning") if k in result},
            "stages": [{k: s[k] for k in ("stage", "failure_kind", "finish_reason", "prompt_tokens",
                                          "completion_tokens", "max_tokens") if s.get(k) is not None}
                       for s in stages],
        }

    output = []
    for item in report:
        row = {"job_id": item["job_id"], "saved": scores(item["saved"])}
        if "comparison" in item:
            row["comparison"] = {mode: run(r) for mode, r in item["comparison"].items()}
        elif "replay" in item:
            row["replay"] = run(item)
        elif "replay_error" in item:
            row["failed_stage"] = "eligibility"
        output.append(row)
    return output


def _replay(model, decision, profile, rubrics, details):
    score, attempts = _score_job(model, decision, profile, rubrics)
    metrics = ("stage", "attempt", "latency_ms", "failure_kind", "error", "max_tokens",
               "finish_reason", "prompt_tokens", "completion_tokens", "reasoning_observed")
    summary = {
        "model_calls": len(attempts),
        "inference_ms": sum(a["latency_ms"] for a in attempts),
        "stages": [{k: a[k] for k in metrics if k in a} for a in attempts],
        "reasoning_observed": any(a.get("reasoning_observed") for a in attempts),
    }
    if score is None:
        failed = next(a for a in reversed(attempts) if a["error"])
        partial = failed.get("partial", {})
        parts = [partial.get("work_reason"), partial.get("reason"), f"{failed['stage']} failed. {failed['error']}"]
        score = {"work_alignment": None, "fit": None, **partial, "reason": " ".join(p for p in parts if p)}
        summary["replay_error"] = failed["error"]
        summary["failed_stage"] = failed["stage"]
    summary["replay"] = score
    if details:
        summary["replay_traces"] = attempts
    return summary


def audit_picks(db, config, day, profile_path, *, replay=False, details=False, compare=False, job_id=None):
    policy = load_filter_policy(config, db)
    rules = selection_rules(config)
    as_of = datetime.combine(day, time.max, policy.timezone)
    with connect_db(db, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT j.*, p.rank, p.track, p.delivered_at, coalesce(s.score_revision,p.score_revision) score_revision,
                   s.work_alignment, s.fit, s.reason, s.evidence, s.model, s.scored_at
            FROM picks p JOIN jobs j ON j.id=p.job_id
            LEFT JOIN job_scores s ON s.rowid=(
                SELECT s2.rowid FROM job_scores s2 WHERE s2.job_id=j.id AND s2.score_revision IN (p.score_revision,?1)
                ORDER BY s2.score_revision=?1 DESC,julianday(s2.scored_at) DESC, s2.rowid DESC LIMIT 1)
            WHERE p.pick_date=?2 ORDER BY p.rank""",
            (SCORE_REVISION, day.isoformat()),
        ).fetchall()
        if job_id is not None:
            rows = [row for row in rows if row["id"] == job_id]
            if not rows:
                raise ValueError(f"Job {job_id} is not in the saved digest for {day}.")
        assessments = {}
        if any(col[1] == "assessment" for col in conn.execute("PRAGMA table_info(job_scores)")):
            for row in rows:
                result = conn.execute(
                    "SELECT assessment FROM job_scores WHERE job_id=? AND score_revision=? AND model=?",
                    (row["id"], row["score_revision"], row["model"]),
                ).fetchone()
                if result:
                    assessments[row["id"]] = json.loads(result[0])
        checks = {}
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='job_availability' AND type='table'"
        ).fetchone():
            checks = {
                row["job_id"]: dict(row)
                for row in conn.execute(
                    """SELECT a.job_id,a.status,a.reason,a.checked_at,a.destination
                FROM job_availability a JOIN picks p ON p.job_id=a.job_id JOIN jobs j ON j.id=a.job_id AND j.url=a.url
                WHERE p.pick_date=?""",
                    (day.isoformat(),),
                )
            }
    ids = {row["id"] for row in rows}
    saved_attempts = defaultdict(list)
    if ids:
        for path in sorted((db.parent / "traces").glob("*.jsonl")):
            with path.open(encoding="utf-8") as trace:
                for line in trace:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict) and record.get("job_id") in ids and record.get("stage"):
                        saved_attempts[record["job_id"]].append({"file": path.name, **record})
    report = []
    pending = []
    for row in rows:
        job = Job(**{f.name: row[f.name] for f in fields(Job)})
        decision = evaluate_job(
            StoredJob(row["id"], job, row["first_seen_at"], False),
            replace(policy, title_exclusions=TitleExclusions()) if row["delivered_at"] else policy,
            cutoff=as_of - timedelta(days=policy.max_age_days),
        )
        floor = policy.alignment_floor(job.location, job.raw_text, job.salary_bands, rules.alignment)
        prior = saved_attempts[row["id"]]
        # Legacy traces carry model and UTC file date but no per-call timestamp.
        # Keep all matching sessions available in --details when attribution is ambiguous.
        stamp = (row["scored_at"] or "")[:10]
        old = [
            a
            for a in prior
            if a.get("model") == row["model"]
            and a["file"][:10] == stamp
            and a.get("score_revision", row["score_revision"]) == row["score_revision"]
        ]
        starts = [i for i, a in enumerate(old) if a["stage"] == "work" and a.get("attempt") in (0, 1)]
        comparable = old[starts[0] :] if len(starts) == 1 else []
        item = {
            "job_id": row["id"],
            "company": job.company,
            "title": job.title,
            "location": job.location,
            "saved": {
                key: row[key] for key in ("model", "score_revision", "work_alignment", "fit", "reason")
            },
            "saved_evidence": json.loads(row["evidence"] or "[]"),
            "original_trace_records_found": len(old),
            "original_inference_ms": sum(a.get("latency_ms", 0) for a in comparable)
            if comparable
            else None,
            "original_model_calls": sum(not a.get("cached") for a in comparable) or None,
            "cached_availability": checks.get(row["id"]),
            "eligibility_on_pick_date": decision.reason,
            "base_pay": decision.pay_label,
            "work_floor": floor,
            "fit_floor": rules.fit,
        }
        assessment = assessments.get(row["id"], {})
        if assessment.get("scorer"):
            item["saved"].update(match=assessment.get("match"), credential_block=bool(assessment.get("credential_block")))
        if replay or compare:
            item["comparison_scorer"] = "Historical Qwen"
        if details:
            item.update(stored_description=job.raw_text, original_traces=old,
                        saved_assessment=assessments.get(row["id"]))
        if replay and not compare and decision.reason != "excluded_employer":
            result = availability.probe(job.url, job.title, datetime.now(policy.timezone).timestamp())
            item["availability_now"] = {
                "status": result.status,
                "reason": result.reason,
                "url": result.destination,
            }
        if replay or compare:
            if decision.tracks:
                pending.append((item, decision))
            else:
                item["replay_error"] = f"Cannot score this posting under current filters ({decision.reason})."
        report.append(item)
    if not pending:
        return report

    settings = _load_settings(config, policy.maximum_required_years)
    profile = load_profile(profile_path)
    rubrics = {t.name: _read_rubric(t, db.parent) for t in policy.tracks}
    if compare:
        settings = replace(settings, parallel_slots=1)

    def run_mode(mode):
        with (
            model_server(settings, project_dir=config.parent, benchmark=mode),
            httpx.Client(timeout=120, trust_env=False, follow_redirects=False) as client,
        ):
            model = LocalModel.connect(client, settings.base_url, settings.model)
            if mode:
                model = replace(model, reasoning=True)
            for item, decision in pending:
                result = _replay(model, decision, profile, rubrics, details)
                if not compare:
                    item.update(result)
                    continue
                key = "on" if mode else "off"
                item.setdefault("comparison", {})[key] = result
                if result["reasoning_observed"] != mode or any(
                    step.get("reasoning_observed", mode) != mode for step in result["stages"]
                ):
                    result["mode_warning"] = "Observed reasoning did not confirm the requested mode."
                if result.get("replay_error"):
                    item["replay_error"] = "One or more comparison runs failed. Inspect comparison."

    with stage_lock(db, "triage_database"), stage_lock(db, "models"):
        # Never start two models together or reuse an uncontrolled listener for a comparison.
        run_mode(False if compare else None)
        if compare:
            try:
                run_mode(True)
            except (LocalModelError, OSError, httpx.HTTPError) as failure:
                # Retain the baseline if this llama.cpp build cannot start with reasoning enabled.
                for item, _ in pending:
                    if "on" not in item["comparison"]:
                        item["comparison"]["on"] = {"failed_stage": "server_start", "replay_error": str(failure)}
                        item["replay_error"] = "Could not finish the reasoning comparison."
    return report
