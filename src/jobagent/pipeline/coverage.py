"""Read-only inventory and review progress for the local job database."""
from collections import Counter
from datetime import UTC, datetime
import json
from pathlib import Path

from jobagent.db import SCORE_REVISION, connect_db
from jobagent.pipeline.company_sites import summary
from jobagent.pipeline.discovery import excluded_count
from jobagent.pipeline.filters import filter_database, filter_session, load_filter_policy
from jobagent.pipeline.triage import scoring_queue
from jobagent.sources.himalayas import next_page


def show_coverage(db_path: Path, config: Path, phrase: str | None = None) -> None:
    phrase = " ".join(phrase.casefold().split()) if phrase else None
    policy, now = load_filter_policy(config), datetime.now(UTC)
    with filter_session():
        tiers = scoring_queue(db_path, policy, now)
        reasons = Counter(d.reason for d in filter_database(db_path, policy, now=now, include_scored=True))
    excluded = excluded_count(db_path, config, now, reasons["excluded_employer"])
    print(f"Employer exclusions (excluded_employer) · {excluded}")
    print(f"Title exclusions (excluded_title) · {reasons['excluded_title']}")
    print(f"Freelance AI gigs excluded (freelance_gig) · {reasons['freelance_gig']}")
    print(f"Location exclusions · {reasons['outside_location']} outside · {reasons['uncertain_location']} uncertain")
    waiting = {d.job.id for jobs in tiers.values() for d in jobs}
    with connect_db(db_path, read_only=True) as conn:
        conn.execute("BEGIN")
        print(summary(conn))
        jobs = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        scored = {i for (i,) in conn.execute("SELECT DISTINCT job_id FROM job_scores WHERE score_revision=?", (SCORE_REVISION,))}
        delivered = {i for (i,) in conn.execute("""
            SELECT job_id FROM picks WHERE delivered_at IS NOT NULL
            UNION ALL SELECT job_id FROM stretch_picks WHERE delivered_at IS NOT NULL""")}
        print(f"Local database · {jobs} full postings · {len(scored)} jobs scored by Nemotron · {len(delivered)} delivered")
        hc_known = conn.execute("SELECT COUNT(*) FROM hiringcafe_seen").fetchone()[0]
        hc_waiting = conn.execute("SELECT COUNT(*) FROM hiringcafe_queue").fetchone()[0]
        print(f"HiringCafe · {hc_known} distinct IDs recorded · {hc_waiting} waiting for full descriptions")
        latest = conn.execute("""SELECT phrase, MAX(day) FROM nextplay_pages
            WHERE ? IS NULL OR phrase=? COLLATE NOCASE GROUP BY phrase ORDER BY phrase""",
                              (phrase, phrase)).fetchall()
        if latest:
            print("Next Play · most recent search for each phrase")
        for term, day in latest:
            pages = conn.execute("""SELECT start, ids FROM nextplay_pages
                WHERE phrase=? AND day=? ORDER BY start""", (term, day)).fetchall()
            ids = {key for _, page in pages for key in json.loads(page)}
            listings = conn.execute("""SELECT job_id,substr(first_seen,1,10) FROM nextplay_listings
                WHERE external_id IN (SELECT value FROM json_each(?))""", (json.dumps(sorted(ids)),)).fetchall()
            fresh = sum(seen == day for _, seen in listings)
            known = {i for i, _ in listings if i is not None}
            offsets = ", ".join(str(p[0]) for p in pages)
            print(f"  {term} · {day} · offsets {offsets} · {fresh} new IDs, {len(ids)-fresh} repeats · "
                  f"{len(known)} linked jobs · {len(known & waiting)} awaiting scoring · "
                  f"{len(known & scored)} scored · {len(known & delivered)} delivered")
        # Pick the most recent day on which this particular phrase was checked.
        query_filter = "(? IS NULL OR CASE WHEN json_valid(q.key) THEN json_extract(q.key,'$.search') END=?)"
        last = conn.execute(f"""SELECT MAX(r.run_date) FROM hiringcafe_runs r, json_each(r.searches) q
            WHERE {query_filter}""", (phrase, phrase)).fetchone()[0]
        if last:
            groups = conn.execute(f"""SELECT q.value FROM hiringcafe_runs r, json_each(r.searches) q
                WHERE r.run_date=? AND {query_filter}""", (last, phrase, phrase)).fetchall()
            seen = {i for (ids,) in groups for i in json.loads(ids)}
            new = conn.execute("""SELECT COUNT(*) FROM hiringcafe_seen WHERE first_seen_on=?
                               AND external_id IN (SELECT value FROM json_each(?))""",
                               (last, json.dumps(sorted(seen)))).fetchone()[0]
            print(f"  {last} · {len(groups)} bounded searches · {len(seen)} distinct IDs · {new} first seen that day · "
                  f"{len(seen) - new} seen earlier · further pages unavailable")
        print("Himalayas US remote search history")
        rows = conn.execute("""SELECT phrase, MAX(run_date) FROM himalayas_pages
            WHERE (? IS NULL OR phrase=?) GROUP BY phrase ORDER BY phrase""", (phrase, phrase)).fetchall()
        if not rows:
            print("  No completed pages recorded for this search yet.")
        for term, day in rows:
            pages = conn.execute("""SELECT page,returned,new_ids,estimated_total FROM himalayas_pages
                                 WHERE phrase=? AND run_date=? ORDER BY page""", (term, day)).fetchall()
            hits = conn.execute("""SELECT l.job_id FROM himalayas_hits h JOIN himalayas_listings l USING(guid)
                WHERE h.phrase=?""", (term,)).fetchall()
            job_ids = {i for (i,) in hits}
            returned = sum(p[1] for p in pages)
            first_seen = sum(p[2] for p in pages)
            estimate = pages[0][3]
            checked = ", ".join(str(p[0]) for p in pages)
            end = any(p[1] == 0 for p in pages)
            resume = "reached an empty page, next pass starts at the top" if end else f"next backfill page {next_page(conn, term, day)}"
            print(f"  {term} · {day} · pages {checked} · {first_seen} new IDs, {returned-first_seen} repeats · {resume}")
            print(f"    {len(hits)} distinct IDs seen across runs · latest provider estimate {estimate if estimate is not None else 'unavailable'}")
            print(f"    {len(job_ids & waiting)} eligible and awaiting scoring · {len(job_ids & scored)} scored · "
                  f"{len(job_ids & delivered)} delivered from jobs seen in this search")
    print(f"Local review queue · {len(waiting)} eligible full postings awaiting a score")
