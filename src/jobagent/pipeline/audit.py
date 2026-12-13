"""Replay a saved digest locally without modifying scores, reservations or Discord."""

from collections import defaultdict
from contextlib import ExitStack
from dataclasses import fields
from datetime import datetime, time, timedelta
import json
import sqlite3

import httpx

from jobagent.db import StoredJob, connect_db, stage_lock
from jobagent.pipeline import availability
from jobagent.pipeline.filters import evaluate_job, load_filter_policy
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.selection import selection_rules
from jobagent.pipeline.triage import _load_settings, _read_rubric, _score_job, load_profile
from jobagent.providers.local import LocalModel
from jobagent.providers.server import model_server


def audit_picks(db, config, day, profile_path, *, replay=False, details=False):
    policy = load_filter_policy(config)
    rules = selection_rules(config)
    as_of = datetime.combine(day, time.max, policy.timezone)
    with connect_db(db, read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT j.*, p.rank, p.track, p.score_revision,
                   s.work_alignment, s.fit, s.reason, s.evidence, s.model, s.scored_at
            FROM picks p JOIN jobs j ON j.id=p.job_id
            LEFT JOIN job_scores s ON s.rowid=(
                SELECT s2.rowid FROM job_scores s2 WHERE s2.job_id=j.id AND s2.score_revision=p.score_revision
                AND s2.track=p.track ORDER BY julianday(s2.scored_at) DESC, s2.rowid DESC LIMIT 1)
            WHERE p.pick_date=? ORDER BY p.rank""",
            (day.isoformat(),),
        ).fetchall()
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
    with ExitStack() as stack:
        model = None
        for row in rows:
            job = Job(**{f.name: row[f.name] for f in fields(Job)})
            decision = evaluate_job(
                StoredJob(row["id"], job, row["first_seen_at"], False),
                policy,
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
            starts = [i for i, a in enumerate(old) if a["stage"] == "work" and a.get("attempt") == 1]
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
                "original_model_calls": len(comparable) or None,
                "cached_availability": checks.get(row["id"]),
                "eligibility_on_pick_date": decision.reason,
                "base_pay": decision.pay_label,
                "work_floor": floor,
                "fit_floor": rules.fit,
            }
            if details:
                item.update(stored_description=job.raw_text, original_traces=old)
            if replay:
                result = availability.probe(job.url, job.title, datetime.now(policy.timezone).timestamp())
                item["availability_now"] = {
                    "status": result.status,
                    "reason": result.reason,
                    "url": result.destination,
                }
                if decision.tracks:
                    if model is None:
                        settings = _load_settings(config, policy.maximum_required_years)
                        profile = load_profile(profile_path)
                        rubrics = {t.name: _read_rubric(t, db.parent) for t in policy.tracks}
                        stack.enter_context(stage_lock(db, "triage_database"))
                        stack.enter_context(model_server(settings, project_dir=config.parent))
                        client = stack.enter_context(
                            httpx.Client(timeout=120, trust_env=False, follow_redirects=False)
                        )
                        model = LocalModel.connect(client, settings.base_url, settings.model)
                    score, attempts = _score_job(model, decision, profile, rubrics)
                    item.update(
                        replay=score,
                        model_calls=len(attempts),
                        inference_ms=sum(a["latency_ms"] for a in attempts),
                    )
                    if score is None:
                        item["replay_error"] = attempts[-1]["error"]
                    if details:
                        item["replay_traces"] = attempts
            report.append(item)
    return report
