"""Aggregate pilot metrics without reading profiles, scores, feedback or Discord state."""
from collections import Counter
from datetime import timedelta
import json
from pathlib import Path
import re
from statistics import median
from urllib.parse import parse_qs, urlsplit

from jobagent.db import StoredJob, connect_db
from jobagent.pipeline.filters import application_effort, evaluate_job, posting_timestamp
from jobagent.pipeline.normalize import Job, _canonical_url
from jobagent.pipeline.titles import words
from jobagent.sources.pilot_feeds import native_alias, safe_url, stamp


def _generic_link(url):
    parts = urlsplit(url)
    return not parts.query and parts.path.strip("/").lower() in {
        "", "careers", "jobs", "apply", "login", "signin", "register", "careers/login", "jobs/login",
    }


def _url_aliases(url, company):
    if not safe_url(url) or _generic_link(url):
        return set()
    p = urlsplit(_canonical_url(url) or url)
    host = p.hostname.lower()
    path = p.path.rstrip("/")
    keys = {f"url:{host}{path}?{p.query}"} if p.query else {f"url:{host}{path}"}
    ats, _ = application_effort(url)
    key = ""
    if ats == "greenhouse":
        match = re.search(r"/(?:jobs|embed/job_app)/(\d+)(?:/|$)", path)
        key = (parse_qs(p.query).get("gh_jid") or [match[1] if match else ""])[0]
    if ats in {"ashby", "lever"}:
        match = re.search(r"/([\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12})(?:/|$)", path, re.I)
        key = match[1] if match else ""
    if key:
        keys.add(native_alias(ats, key, company))
        if ats in {"ashby", "lever"}:
            keys.add(f"uuid:{ats}:{key.casefold()}")
    return keys


def _identity(job, aliases):
    keys = _url_aliases(job.url, job.company)
    for alias in aliases:
        if alias.startswith("url:"):
            keys.update(_url_aliases(alias[4:], job.company))
        if alias.startswith("native:"):
            _, company, ats, external_id = alias.split(":", 3)
            keys.add(native_alias(ats, external_id, company))
    for key in list(keys):
        if match := re.fullmatch(r"native:.*:(lever|ashby):([\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12})", key):
            keys.add(f"uuid:{match[1]}:{match[2]}")
    return keys


def _company_title(company, title):
    name = re.sub(r"\s+(?:incorporated|inc|llc|corp|corporation|ltd)$", "", words(company))
    return name, words(title)


def _link_quality(url, aliases):
    if not safe_url(url):
        return "missing"
    if _generic_link(url):
        return "generic_page"
    if "link:posting_only" in aliases:
        return "listing_link_only"
    host = urlsplit(url).hostname
    if host in {"freehire.me", "www.freehire.me", "hiringcafe.com", "himalayas.app"}:
        return "aggregator_link"
    ats, _ = application_effort(url)
    if ats != "unknown" or host.endswith((".myworkdaysite.com", ".icims.com", ".oraclecloud.com",
                                          ".smartrecruiters.com", ".successfactors.com", ".taleo.net")):
        return "recognized_ats_link"
    return "other_external_link"


def benchmark(db, baselines: list[Path], policy, now):
    base_keys, base_titles, counts = set(), set(), Counter()
    missing = []
    # Only identity fields from the baseline. Include jobs previously shown or screened out.
    for path in dict.fromkeys(baselines):
        if not path.is_file():
            missing.append(str(path))
            continue
        with connect_db(path, read_only=True) as baseline:
            for source, company, title, url in baseline.execute("SELECT source,company,title,url FROM jobs"):
                counts[source] += 1
                base_keys.update(_url_aliases(url, company))
                base_titles.add(_company_title(company, title))
    cutoff = now - timedelta(days=policy.max_age_days)
    sources, eligible = {}, {}
    for name, in db.execute("""SELECT source FROM records WHERE observed>=?
                              UNION SELECT source FROM sampled_sources WHERE last_observed>=? ORDER BY source""",
                            (stamp(cutoff), stamp(cutoff))):
        quality, reasons, ages = Counter(), Counter(), []
        ids, with_desc, substantial, first_dated, known_first = 0, 0, 0, 0, 0
        matches, flagged_test = [], 0
        rows = db.execute("SELECT job,aliases,first_seen,observed FROM records WHERE source=? AND observed>=?",
                          (name, stamp(cutoff)))
        for payload, alias_json, first_seen, observed in rows:
            job = Job(**json.loads(payload))
            aliases = json.loads(alias_json)
            ids += 1
            quality[_link_quality(job.url, aliases)] += 1
            with_desc += bool(job.raw_text.strip())
            substantial += len(job.raw_text.strip()) >= 500
            posted = posting_timestamp(job.posted_at, "")
            if posted:
                ages.append(round((now - posted).total_seconds() / 86400, 2))
            first_date = posting_timestamp(first_seen, "")
            known_first += first_date is not None
            first_dated += bool(first_date and now - timedelta(days=7) <= first_date <= now)
            decision = evaluate_job(StoredJob(0, job, first_seen or observed, False), policy, cutoff=cutoff)
            reason = decision.reason
            if not job.title or not job.company:
                reason = "missing_title_or_employer"
            elif decision.eligible and not job.url:
                reason = "missing_application_link"
            reasons[reason] += 1
            if reason == "eligible":
                flagged_test += bool(re.search(r"\b(?:integration sandbox|test posting|test requisition)\b",
                                               f"{job.company} {job.title}", re.I))
                matches.append((_identity(job, aliases), _company_title(job.company, job.title)))
        sources[name] = {"distinct_source_ids": ids, "eligible_ids": len(matches), "filter_results": dict(reasons),
                         "description_present": with_desc, "description_500plus_chars": substantial,
                         "apply_links": dict(quality), "known_publication_date": len(ages),
                         "published_last_7d": sum(0 <= age <= 7 for age in ages),
                         "median_publication_age_days": round(median(ages), 1) if ages else None,
                         "eligible_with_test_markers": flagged_test, "known_first_seen_date": known_first, "first_seen_last_7d": first_dated}
        eligible[name] = matches
    # Connected exact URL or native-ID aliases represent one opening. Title matches remain explicitly uncertain.
    groups, lookup = {}, {}
    group_number = 0
    for source, matches in eligible.items():
        for keys, title in matches:
            overlaps = {lookup[key] for key in keys if key in lookup}
            group_number += 1
            group = min(overlaps) if overlaps else group_number
            entry = groups.setdefault(group, [set(), set(), set()])
            for previous in overlaps - {group}:
                merged = groups.pop(previous)
                for dest, values in zip(entry, merged):
                    dest.update(values)
            entry[0].add(source)
            entry[1].update(keys)
            entry[2].add(title)
            for key in entry[1]:
                lookup[key] = group
    has_baseline = bool(set(baselines) - {Path(p) for p in missing})
    for source, stats in sources.items():
        by_source = [e for e in groups.values() if source in e[0]]
        unknown = [e for e in by_source if not e[1].intersection(base_keys)]
        stats["unique_eligible"] = len(by_source)
        titles = Counter(title for _, _, ts in by_source for title in ts)
        stats["repeated_eligible_employer_title_groups"] = sum(n > 1 for n in titles.values())
        stats["also_in_baseline_exact"] = len(by_source) - len(unknown) if has_baseline else None
        stats["possible_additional_baseline_matches"] = sum(bool(t & base_titles) for _, _, t in unknown) if has_baseline else None
        stats["new_to_baseline_conservative"] = sum(not t.intersection(base_titles) for _, _, t in unknown) if has_baseline else None
    both = len(sources) == 2
    one_side = {s: set().union(*(t for ss, _, t in groups.values() if ss == {s})) for s in sources}
    if both and has_baseline:
        for name, stats in sources.items():
            other = next(s for s in sources if s != name)
            stats["exclusive_new_conservative"] = sum(ss == {name} and not keys.intersection(base_keys)
                and titles.isdisjoint(base_titles) and titles.isdisjoint(one_side[other]) for ss, keys, titles in groups.values())
    return {"baseline_rows_by_source": dict(counts), "baseline_missing": missing,
            "sources": sources, "eligible_in_both_exact": sum(len(s) == 2 for s, _, _ in groups.values()) if both else None,
            "possible_cross_source_company_titles": len(set.intersection(*one_side.values())) if both else None,
            "unique_eligible_union": len(groups),
            "new_to_baseline_union_conservative": sum(not keys.intersection(base_keys) and not titles.intersection(base_titles)
                                                        for _, keys, titles in groups.values()) if has_baseline else None}


def show_report(report):
    for source, run in report["run"].items():
        print(f"{source} · {run['status']} · {run['requests']} requests · {run.get('rows_returned', 0)} rows returned")
        if run.get("error"):
            print(f"  {run['error']}")
        if run["status"] == "key needed":
            print("  Set HEADCOUNT_LABS_API_KEY in your local .env and run with --env-file .env.")
        for batch in run.get("batches", []):
            print(f"  {batch['count']:>7,} matching · {batch['query']} · {batch.get('status', 'count only')}")
    summary = report["benchmark"]
    print("Cumulative sample within the configured age window")
    for source, stats in summary["sources"].items():
        print(f"  {source} · {stats['distinct_source_ids']} distinct IDs · {stats['unique_eligible']} unique eligible")
        new = stats["new_to_baseline_conservative"]
        print(f"    New to baseline (conservative): {new if new is not None else 'unmeasured'}")
        print(f"    At least 500 description characters: {stats['description_500plus_chars']} · "
              f"published in last 7 days: {stats['published_last_7d']} · application links: {stats['apply_links']}")
    if summary["eligible_in_both_exact"] is not None:
        print(f"  Eligible in both by exact link or ATS ID: {summary['eligible_in_both_exact']}")
    if report.get("historical_gaps"):
        print(f"  Incomplete historical windows: {report['historical_gaps']}")
    if summary["baseline_missing"]:
        print("  Baseline unavailable: " + ", ".join(summary["baseline_missing"]))
