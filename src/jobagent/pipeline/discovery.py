"""Move eligible local source records into the ordinary résumé-scoring inventory."""
from datetime import timedelta
import json
import os
from pathlib import Path

from jobagent.db import StoredJob, connect_db, store_job
from jobagent.pipeline.filters import evaluate_job, load_filter_policy, posting_timestamp
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.source_pilot import run_pilot
from jobagent.pipeline.source_report import is_test_listing
from jobagent.sources.pilot_feeds import stamp


def fallback_settings(config: Path) -> tuple[bool, int]:
    settings = json.loads(config.read_text(encoding="utf-8")).get("discovery_fallback", {})
    if not isinstance(settings, dict):
        raise ValueError("discovery_fallback must be a configuration object.")
    enabled, limit = settings.get("enabled", False), settings.get("requests_per_source_per_night", 8)
    if type(enabled) is not bool or type(limit) is not int or not 2 <= limit <= 60:
        raise ValueError("discovery_fallback needs a boolean enabled and a nightly request limit from 2 to 60.")
    return enabled, limit


def import_cached(db_path: Path, config: Path, as_of, source=None, ids=None) -> int:
    cache = db_path.with_name("source-pilot.db")
    if not cache.is_file() or ids == []:
        return 0
    policy = load_filter_policy(config)
    cutoff = as_of - timedelta(days=policy.max_age_days)
    added = 0
    with connect_db(cache, read_only=True) as local, connect_db(db_path) as inventory:
        if not local.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone():
            return 0
        rows = local.execute("""SELECT source,external_id,job,first_seen,aliases,observed FROM records
            WHERE observed>=? AND source IN ('freehire','headcount')
            AND (? IS NULL OR (source=? AND external_id IN (SELECT value FROM json_each(?))))
            ORDER BY observed DESC""", (stamp(cutoff), source, source, json.dumps(ids)))
        inventory.execute("BEGIN IMMEDIATE")
        for provider, external_id, payload, seen, aliases, observed in rows:
            key = f"provider:{provider}:{external_id}"
            if inventory.execute("SELECT 1 FROM job_aliases WHERE alias=?", (key,)).fetchone():
                continue
            job = Job(**json.loads(payload))
            if job.source != provider or not all((job.company, job.title, job.url, job.raw_text.strip())) or is_test_listing(job):
                continue
            first_seen = posting_timestamp(seen, observed)
            if first_seen is None:
                continue
            stored = StoredJob(0, job, stamp(first_seen), False)
            if evaluate_job(stored, policy, cutoff=cutoff).eligible:
                _, new = store_job(inventory, job, external_id=external_id, aliases=json.loads(aliases),
                                   first_seen=stored.first_seen_at)
                added += new
    return added


def fetch_one_page(db_path: Path, config: Path, source: str, day, request_limit: int):
    # A manual comparison and a scheduled page share the same lock, cursors, IDs and quota ledger.
    result = run_pilot(db_path.with_name("source-pilot.db"), config, [], [source],
                       os.getenv("HEADCOUNT_LABS_API_KEY"), night=day.isoformat(),
                       request_limit=request_limit, max_records=100, page_size=10)
    return result["run"][source]
