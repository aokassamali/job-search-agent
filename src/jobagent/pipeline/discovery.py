"""Move eligible local source records into the ordinary résumé-scoring inventory."""
from datetime import timedelta
from hashlib import sha256
import json
import os
from pathlib import Path

from jobagent.db import StoredJob, connect_db, read_stored_jobs, store_job
from jobagent.pipeline import exclusions
from jobagent.pipeline.filters import evaluate_job, initial_rejection, load_filter_policy, posting_timestamp
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.source_pilot import run_pilot
from jobagent.pipeline.source_report import is_test_listing
from jobagent.sources.pilot_feeds import priority_search, stamp


def fallback_settings(config: Path) -> tuple[bool, int]:
    settings = json.loads(config.read_text(encoding="utf-8")).get("discovery_fallback", {})
    if not isinstance(settings, dict):
        raise ValueError("discovery_fallback must be a configuration object.")
    enabled, limit = settings.get("enabled", False), settings.get("requests_per_source_per_night", 8)
    if type(enabled) is not bool or type(limit) is not int or not 2 <= limit <= 60:
        raise ValueError("discovery_fallback needs a boolean enabled and a nightly request limit from 2 to 60.")
    return enabled, limit


def excluded_count(db_path, config, now, inventory=None):
    """Count current exclusions once, including records screened out before import."""
    if exclusions.load(db_path) is exclusions.EMPTY:
        return 0
    if inventory is None:
        policy = load_filter_policy(config, db_path)
        cutoff = now - timedelta(days=policy.max_age_days)
        jobs = read_stored_jobs(db_path, include_scored=True, pick_date=policy.pick_date(now))
        inventory = sum(initial_rejection(job, policy, cutoff) == "excluded_employer" for job in jobs)
    return inventory + import_cached(db_path, config, now, count_excluded=True)


def import_cached(db_path: Path, config: Path, as_of, source=None, ids=None, *, count_excluded=False) -> int:
    policy = load_filter_policy(config, db_path)
    cache = db_path.with_name("source-pilot.db")
    if not cache.is_file() or ids == []:
        return 0
    cutoff = as_of - timedelta(days=policy.max_age_days)
    added = 0
    with connect_db(cache, read_only=True) as local, connect_db(db_path, read_only=count_excluded) as inventory:
        if not local.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone():
            return 0
        rows = local.execute("""SELECT source,external_id,job,first_seen,aliases,observed FROM records
            WHERE observed>=? AND source IN ('freehire','headcount')
            AND (? IS NULL OR (source=? AND external_id IN (SELECT value FROM json_each(?))))
            ORDER BY observed DESC""", (stamp(cutoff), source, source, json.dumps(ids)))
        inventory.execute("BEGIN" if count_excluded else "BEGIN IMMEDIATE")
        for provider, external_id, payload, seen, aliases, observed in rows:
            key = f"provider:{provider}:{external_id}"
            known = inventory.execute("SELECT job_id FROM job_aliases WHERE alias=?", (key,)).fetchone()
            if count_excluded and known:
                continue
            digest = sha256(payload.encode()).hexdigest()
            previous = inventory.execute("SELECT observed,digest FROM source_import_state WHERE source=? AND external_id=?",
                                         (provider, external_id)).fetchone() if known else None
            if previous and previous[0] > observed:
                continue
            if previous and previous[1] == digest:
                if previous[0] != observed:
                    inventory.execute("UPDATE source_import_state SET observed=? WHERE source=? AND external_id=?",
                                      (observed, provider, external_id))
                continue
            job = Job(**json.loads(payload))
            if known and job.source == provider and job.expires_at is not None and job.expires_at <= as_of.timestamp():
                inventory.execute("UPDATE jobs SET expires_at=? WHERE id=? AND source=?", (job.expires_at, known[0], provider))
            elif job.source != provider or not all((job.company, job.title, job.url, job.raw_text.strip())) or is_test_listing(job):
                continue
            else:
                first_seen = posting_timestamp(seen, observed)
                if first_seen is None:
                    continue
                stored = StoredJob(0, job, stamp(first_seen), False)
                if count_excluded:
                    added += initial_rejection(stored, policy, cutoff) == "excluded_employer"
                    continue
                if not known and not evaluate_job(stored, policy, cutoff=cutoff).eligible:
                    continue
                _, new = store_job(inventory, job, external_id=external_id, aliases=json.loads(aliases),
                                   first_seen=stored.first_seen_at)
                added += new
            inventory.execute("INSERT OR REPLACE INTO source_import_state VALUES (?,?,?,?)",
                              (provider, external_id, observed, digest))
    return added


def fetch_one_page(db_path: Path, config: Path, source: str, day, request_limit: int):
    # A manual comparison and a scheduled page share the same lock, cursors, IDs and quota ledger.
    settings = json.loads(config.read_text(encoding="utf-8"))
    size = settings.get("discovery_fallback", {}).get("page_size", 100)
    if type(size) is not int or not 1 <= size <= 100:
        raise ValueError("discovery_fallback.page_size must be an integer from 1 to 100.")
    result = run_pilot(db_path.with_name("source-pilot.db"), config, [], [source],
                       os.getenv("HEADCOUNT_LABS_API_KEY"), night=day.isoformat(),
                       request_limit=request_limit, max_records=100, page_size=size,
                       priority=priority_search(settings, day, source))
    return result["run"][source]
