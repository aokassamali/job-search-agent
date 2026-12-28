import argparse
from collections import Counter
import csv
from dataclasses import asdict
from datetime import UTC, date, datetime
import json
import os
from pathlib import Path
import sqlite3
import sys

from jobagent import applications, backups
from jobagent.db import SCHEMA_VERSION, DatabaseSchemaError, connect_db, database_counts, initialize_db, upgrade_db_if_needed
from jobagent.discord_bot import run_discord
from jobagent.pipeline import company_sites
from jobagent.pipeline.coverage import show_coverage
from jobagent.pipeline.fetch import boards_for_night, fetch_sources
from jobagent.pipeline.filters import filter_database, load_filter_policy
from jobagent.pipeline.normalize import display_label
from jobagent.pipeline.selection import DailySelection, select_daily
from jobagent.pipeline.triage import triage_database
from jobagent.providers.local import LocalModelError
from jobagent.providers import nemotron
from jobagent.providers.shortlist import ReviewSettings, sign_in_status
from jobagent.scheduler import Pipeline, Schedule, clear_scoring_failure, deferred_scores, discovery_summary, read_stages
from jobagent.service import run_service
from jobagent.sources import himalayas, nextplay, nextplay_auth
from jobagent.sources.boards import load_boards, nightly_board_limit
from jobagent.sources.hiringcafe_mcp import MAX_REQUESTS_PER_DAY, HiringCafeFeed, cafe_feeds


_PLANNED_COMMANDS = {
    "eval": (11, "Compare ranking quality on labeled examples"),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="jobagent",
        description="Build a local shortlist of jobs to review.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data"),
        help="Directory containing agent.db (default: data)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create the local database")
    copies = commands.add_parser("backups", help="List or restore nightly backups")
    copies.add_argument("--config", type=Path, default=Path("config.yaml"))
    restore = copies.add_subparsers(dest="backup_action").add_parser("restore")
    restore.add_argument("date", metavar="DATE")
    restore.add_argument("--yes", action="store_true")
    restore.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    commands.add_parser("status", help="Show the local database and its row counts")
    contacts = commands.add_parser("contacts", help="Show contact configuration and non-personal outcome codes")
    contacts.add_argument("--contracts", action="store_true", help="Check Monid metadata only within existing caps")
    site = commands.add_parser("site", aliases=["outreach"], help="Open the private job site")
    mode = site.add_mutually_exclusive_group()
    mode.add_argument("--link", action="store_true", help="Print the private link without starting the site")
    mode.add_argument("--demo", action="store_true", help="Use temporary fictional data and no providers")
    site.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    site.add_argument("--port", type=int, help="Change the saved port (default 8791) or the demo port (default 8793)")
    site.add_argument("--config", type=Path, default=Path("config.yaml"))
    release = site.add_subparsers(dest="site_action").add_parser(
        "release-undecided", help="Preview or release undecided Qwen deliveries for a second look")
    release.add_argument("--yes", action="store_true", help="Apply the move instead of previewing it")
    release.add_argument("--undo", action="store_true", help="Restore still-undecided original receipts")
    release.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    applied = commands.add_parser("applied", help="Log completed applications by public posting URL or paste one per line")
    applied.add_argument("urls", nargs="*", metavar="URL")
    history = commands.add_parser("applications", help="List application history from pasted links and Discord")
    history.add_argument("--csv", action="store_true", help="Write CSV to stdout")
    ratings = commands.add_parser("ratings", help="Print your explicit Discord work and fit ratings as local JSON lines")
    ratings.add_argument("--with-posting", action="store_true", help="Include the stored job description for offline review")
    review = commands.add_parser("reviews", help="Check progress on independent work and fit ratings")
    review.set_defaults(demo=False, link=False)
    review.add_argument("--config", type=Path, default=Path("config.yaml"))
    mode = review.add_mutually_exclusive_group()
    mode.add_argument("--practice", action="store_true", help="Rate stored jobs in sets of five until you pause or reach 400")
    mode.add_argument("--interface", choices=("web", "discord"), help="Select practice delivery for the WSL service")
    mode.add_argument("--web", action="store_true", help="Alias of jobagent site")
    review.add_argument("--port", type=int, help="Change the saved site port with --interface or --web")
    mode.add_argument("--inventory", action="store_true", help="Count eligible unseen examples without drawing new jobs")
    mode.add_argument("--export", choices=("train", "holdout"), help="Write one blind partition as JSONL with job text")
    pilot = commands.add_parser("pilot", help="Run an offline scoring experiment on independent ratings")
    pilot.add_argument("action", choices=("prepare", "status", "train", "hybrid", "evaluate", "report", "run", "smoke"))
    pilot.add_argument("name", nargs="?", help="Private experiment name under the data directory")
    pilot.add_argument("--profile", type=Path, help="Private resume used only when preparing the snapshot")
    pilot.add_argument("--config", type=Path, default=Path("config.yaml"))
    pilot.add_argument("--context", type=_positive_int, default=8192, help="Full local context per prompt")
    pilot.add_argument("--final", action="store_true", help="Use the held-out employers for the final evaluation")
    qlora = commands.add_parser("qlora", help="Prepare private training prompts or evaluate returned predictions")
    qlora.add_argument("action", choices=("prepare", "compare", "report"))
    qlora.add_argument("name", help="Name shared with the local pilot")
    qlora.add_argument("--config", type=Path, default=Path("config.yaml"))
    qlora.add_argument("--profile", type=Path)
    qlora.add_argument("--train-jobs", type=_positive_int, help="Nested training subset for development curves")
    qlora.add_argument("--results", type=Path, help="Worker results JSON to compare locally")
    qlora.add_argument("--final", action="store_true", help="Lock the development run and use held-out employers")
    show = commands.add_parser("show-job", help="Read complete stored postings and their links offline")
    show.add_argument("--config", type=Path, default=Path("config.yaml"))
    show.add_argument("ids", type=_positive_int, nargs="+", metavar="ID")
    opening = commands.add_parser("record-opening", help="Record an earlier Open since date from a Himalayas listing")
    opening.add_argument("url", help="Exact public Himalayas listing URL")
    opening.add_argument("opened", type=date.fromisoformat, metavar="YYYY-MM-DD")
    scorer = commands.add_parser("scorer", help="Install or check the private Nemotron scorer")
    tasks = scorer.add_subparsers(dest="action", required=True)
    install = tasks.add_parser("install", help="Record the model and server and copy the private rating layer")
    for name in ("model", "server", "head", "labels"):
        install.add_argument("--" + name, required=True, type=Path)
    check = tasks.add_parser("check", help="Check the installation or score a fictional job")
    mode = check.add_mutually_exclusive_group()
    mode.add_argument("--reference", type=Path, help="Compare private reference distributions")
    mode.add_argument("--quick", action="store_true", help="Check files and free graphics memory without loading the model")
    commands.add_parser("model-status", help="List llama.cpp devices using the WSL launcher without loading the model")
    np = commands.add_parser("nextplay", help="Manage local Next Play read-only access")
    np.add_argument("action", choices=("login", "status", "logout"))
    ranker = commands.add_parser("ranker-status", help="Check shortlist CLI sign-ins without running inference")
    ranker.add_argument("--config", type=Path, default=Path("config.yaml"))
    sources = commands.add_parser("sources", help="List enabled job sources and the configured company boards")
    sources.add_argument("--config", type=Path, default=Path("config.yaml"))
    sources.add_argument("--boards", type=Path, help="Override the local company board list")
    pilot = commands.add_parser("source-pilot", help="Benchmark FreeHire and Headcount separately from daily picks")
    pilot.add_argument("--source", choices=("both", "freehire", "headcount"), default="both")
    pilot.add_argument("--config", type=Path, default=Path("config.yaml"))
    pilot.add_argument("--baseline-db", type=Path, action="append", help="Read-only inventory to compare (repeatable)")
    pilot.add_argument("--count-only", action="store_true", help="Count matching pools without fetching job rows")
    pilot.add_argument("--max-records", type=_positive_int, default=200, help="Maximum rows per source this run")
    pilot.add_argument("--page-size", type=_positive_int, default=10, help="One page per title batch per run, 1–100")
    pilot.add_argument("--json", action="store_true", help="Print aggregate metrics and counts by query as JSON")
    coverage = commands.add_parser("coverage", help="Show discovery history, saved pages and review progress")
    coverage.add_argument("--config", type=Path, default=Path("config.yaml"))
    coverage.add_argument("--phrase", help="Limit the search history to this exact phrase")
    fetch_parser = commands.add_parser("fetch", help="Fetch and store public job postings")
    fetch_parser.add_argument("--source", choices=("all", "boards", "hiringcafe", "himalayas", "nextplay"),
                              help="Default: all configured sources, or boards only when --boards is supplied")
    fetch_parser.add_argument("--config", type=Path, default=Path("config.yaml"), help="HiringCafe search configuration")
    fetch_parser.add_argument(
        "--boards",
        type=Path,
        help="Company board config (default: companies.yaml in the data directory, then starter boards)",
    )
    filter_parser = commands.add_parser("filter", help="Check eligibility and label application effort")
    filter_parser.add_argument("--config", type=Path, default=Path("config.yaml"), help="Filter configuration")
    filter_parser.add_argument("--json", action="store_true", help="Include each posting's filter decision as JSON")
    triage_parser = commands.add_parser("triage", help="Score eligible postings with Nemotron")
    triage_parser.add_argument("--config", type=Path, default=Path("config.yaml"), help="Triage configuration")
    triage_parser.add_argument("--profile", type=Path, help="Resume profile (default: master_resume.yaml in the data directory)")
    triage_parser.add_argument("--limit", type=_positive_int, help="Maximum number of eligible postings to process")
    triage_parser.add_argument("--rescore", action="store_true", help="Refresh eligible, unshown scores")
    triage_parser.add_argument("--all", action="store_true", help="Continue into older tiers for evaluation, up to the nightly cap")
    triage_parser.add_argument("--recheck-misses", action="store_true",
                               help="Upgrade undecided deliveries to Nemotron, then preview eligible jobs")
    audit = commands.add_parser("audit-picks", help="Inspect a saved digest and optionally replay it locally")
    audit.add_argument("--date", type=date.fromisoformat, required=True)
    audit.add_argument("--config", type=Path, default=Path("config.yaml"))
    audit.add_argument("--profile", type=Path)
    output = audit.add_mutually_exclusive_group()
    output.add_argument("--details", action="store_true", help="Include stored descriptions and private trace outputs")
    output.add_argument("--summary", action="store_true", help="Show scores, timing, token counts and failures without evidence text")
    replay = audit.add_mutually_exclusive_group()
    replay.add_argument("--replay", action="store_true", help="Research only. Replay the historical Qwen scorer and check links without saving")
    audit.add_argument("--job-id", type=_positive_int, help="Limit the audit to one internal job ID")
    replay.add_argument("--compare-reasoning", action="store_true",
                        help="Compare historical Qwen reasoning off/on sequentially without checking links or saving")
    exclusions_report = commands.add_parser("misses", help="Show saved company-site exclusions offline")
    exclusions_report.add_argument("--date", type=date.fromisoformat, help="Limit to a local check date")
    misses = commands.add_parser("audit-misses", help="Inspect work-aligned jobs just below the fit cutoff offline")
    window = misses.add_mutually_exclusive_group(required=True)
    window.add_argument("--date", type=date.fromisoformat)
    window.add_argument("--recent", action="store_true", help="Show current unshown jobs one point below fit, offline")
    misses.add_argument("--config", type=Path, default=Path("config.yaml"))
    misses.add_argument("--profile", type=Path)
    misses.add_argument("--per-fit", type=_positive_int, default=8, help="Sample size per fit score (default 8)")
    view = misses.add_mutually_exclusive_group()
    view.add_argument("--blind", action="store_true", help="Show local review links and criteria without scores")
    view.add_argument("--summary", action="store_true", help="Show aggregate results without loading a profile or printing job text")
    verify = commands.add_parser("verify-matches", help="Check availability for qualifying saved scores and preview open slots")
    verify.add_argument("--config", type=Path, default=Path("config.yaml"))
    verify.add_argument("--rechecked-on", type=date.fromisoformat, help="Local date for historical Qwen recheck statistics only")
    verify.add_argument("--near-misses", action="store_true", help="Also check the highest-ranked eligible stretch")
    select_parser = commands.add_parser("select", help="Save and show the daily shortlist")
    select_parser.add_argument("--config", type=Path, default=Path("config.yaml"), help="Selection configuration")
    select_parser.add_argument("--boards", type=Path, help="Company board config for target-company tie-breaks")
    select_parser.add_argument("--json", action="store_true", help="Print the daily slots as JSON")
    post_parser = commands.add_parser("post", help="Publish today's picks locally, notify Discord once and listen for existing buttons")
    post_parser.add_argument("--once", action="store_true", help="Publish locally and notify Discord once for today, then exit without listening for buttons")
    post_parser.add_argument("--config", type=Path, default=Path("config.yaml"), help="Selection configuration")
    for name, help_text in (("run", "Catch up work due now and exit"), ("serve", "Schedule runs and listen for Discord feedback")):
        scheduled = commands.add_parser(name, help=help_text)
        if name == "serve":
            scheduled.add_argument("--once", action="store_true", help="Check due work once without starting the site")
        scheduled.add_argument("--config", type=Path, default=Path("config.yaml"))
        scheduled.add_argument("--boards", type=Path, help="Company board configuration")
        scheduled.add_argument("--profile", type=Path, help="Resume profile used for triage")
    for command, (milestone, description) in _PLANNED_COMMANDS.items():
        planned_help = f"{description} (planned for milestone {milestone})"
        commands.add_parser(command, help=planned_help, description=planned_help)

    args = parser.parse_args(argv)
    if args.command == "triage" and args.recheck_misses and (args.all or args.rescore):
        parser.error("--recheck-misses cannot be combined with --all or --rescore")
    if args.command in _PLANNED_COMMANDS:
        milestone, _ = _PLANNED_COMMANDS[args.command]
        print(f"{args.command} is planned for milestone {milestone}.", file=sys.stderr)
        return 2

    db_path = args.data_dir / "agent.db"
    try:
        if args.command == "backups":
            schedule = Schedule.load(args.config)
            if not schedule.backups:
                raise ValueError("Nightly backups are not configured.")
            if args.backup_action:
                backups.restore(schedule.backups, db_path, args.date, args.yes)
            else:
                print("\n".join(backups.listing(schedule.backups, db_path, schedule.zone)) or "No nightly backups.")
            return 0
        if args.command in ("site", "outreach") and args.site_action == "release-undecided":
            from jobagent.release import release_undecided
            if args.demo or args.link or args.port is not None:
                parser.error("release-undecided cannot be combined with --demo, --link or --port")
            count = release_undecided(db_path, yes=args.yes, undo=args.undo)
            verb = "restore" if args.undo else "release"
            noun = "job" if count == 1 else "jobs"
            print(f"{verb.capitalize()}d {count} {noun}." if args.yes else
                  f"Would {verb} {count} {noun}. Use --yes to apply.")
            return 0
        if args.command == "scorer":
            if args.action == "install":
                nemotron.install(args.data_dir, args.model, args.server, args.head, args.labels)
                print(f"Installed {nemotron.NAME}.")
            elif args.quick:
                try:
                    nemotron.load(args.data_dir)
                    free = nemotron.free_memory()
                except nemotron.Unavailable as error:
                    print(error, file=sys.stderr)
                    return 1
                note = f" (low, scoring needs {nemotron.MIN_FREE:,} MiB)" if free < nemotron.MIN_FREE else ""
                print(f"{free} MiB free on the GPU{note}.")
            elif args.reference:
                return nemotron.check_reference(args.data_dir, args.reference)
            else:
                nemotron.check(args.data_dir)
            return 0
        if args.command in ("site", "outreach") or (args.command == "reviews" and args.web):
            from jobagent import review_web
            if args.demo:
                from jobagent import demo
                demo.run(args.port)
                return 0
            grant = review_web.ensure_access(db_path, port=args.port)
            if args.link:
                print(grant.address())
                return 0
            review_web.foreground(db_path, args.config, grant)
            return 0
        if args.command == "qlora":
            from jobagent.pipeline import qlora
            if args.final and args.train_jobs:
                parser.error("Learning curves are development only.")
            qlora.run(args, db_path)
            return 0
        if args.command == "pilot":
            from jobagent.pipeline import pilot
            if (args.action == "smoke") != (args.name is None):
                parser.error("Supply a name for each experiment except smoke.")
            if args.final and args.action not in ("evaluate", "report"):
                parser.error("--final requires evaluate or report.")
            pilot.run(args, db_path)
            return 0
        if args.command == "nextplay":
            return nextplay_auth.manage(db_path, args.action)
        if args.command == "model-status":
            from jobagent.providers.server import model_status
            return int(not model_status(Path.cwd()))
        if args.command == "ranker-status":
            settings = ReviewSettings.load(args.config)
            print("Ranking order: " + " → ".join((*settings.providers, "local")))
            print(f"Daily CLI attempt limit: {settings.daily_limit}")
            ready = True
            for provider in settings.providers:
                status = sign_in_status(provider)
                print(f"  {provider}: {status}")
                ready = ready and status == "signed in"
            return int(not ready)
        if args.command == "source-pilot":
            from jobagent.pipeline.source_pilot import run_pilot
            from jobagent.pipeline.source_report import show_report
            db_path.parent.mkdir(parents=True, exist_ok=True)
            result = run_pilot(db_path.with_name("source-pilot.db"), args.config, args.baseline_db or [db_path],
                               ("freehire", "headcount") if args.source == "both" else (args.source,),
                               os.getenv("HEADCOUNT_LABS_API_KEY"), max_records=args.max_records,
                               page_size=args.page_size, count_only=args.count_only)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                show_report(result)
            return int(any(r["status"] != "ok" for r in result["run"].values()))
        if args.command == "sources":
            board_file = _board_config(db_path, args.boards)
            boards = load_boards(board_file)
            limit = nightly_board_limit(args.config)
            nightly = min(limit, len(boards)) if limit is not None else len(boards)
            from jobagent.pipeline.discovery import fallback_settings
            enabled, limit = fallback_settings(args.config)
            cadence = "when the shortlist still has vacancies" if enabled else "per scheduled night"
            print(f"Direct company boards ({len(boards)}) · {nightly} employers {cadence}")
            print(f"  Employer list from {board_file}")
            for ats in dict.fromkeys(b.ats for b in boards):
                print(f"  {ats} · " + ", ".join(b.name for b in boards if b.ats == ats))
            if cafe_feeds(args.config):
                print("HiringCafe · public MCP search and job details")
            if himalayas.feeds_for(args.config):
                print("Himalayas · public, paginated US-remote keyword search")
            if nextplay.feeds_for(db_path, args.config):
                print("Next Play · read-only MCP configured locally · up to 4 search pages and 12 details daily")
            if enabled:
                print(f"Local-first fallback · FreeHire (public), Headcount Labs (local key), up to {limit} requests each per night")
            return 0
        if args.command == "init":
            initialize_db(db_path)
            print(f"Database schema v{SCHEMA_VERSION} ready at {db_path}")
            return 0
        if args.command == "applied":
            raw = "\n".join(args.urls)
            if not args.urls:
                if sys.stdin.isatty():
                    print("Paste public job links, one per line. Finish with a blank line.", file=sys.stderr)
                    for line in sys.stdin:
                        if not line.strip():
                            break
                        raw += line
                else:
                    raw = sys.stdin.read()
            initialize_db(db_path)
            print(applications.log_links(db_path, raw).summary())
            return 0
        if args.command == "fetch":
            return _fetch(db_path, args.boards, args.config, args.source or ("boards" if args.boards else "all"))

        if args.command in {"run", "serve"}:
            initialize_db(db_path)
            pipeline = Pipeline(db_path, args.config, load_boards(_board_config(db_path, args.boards)),
                                args.profile or args.data_dir / "master_resume.yaml",
                                enable_backups=True, board_file=args.boards)
            return int(not run_service(pipeline, once=args.command == "run" or args.once))

        if not db_path.is_file():
            print(f"Database missing at {db_path}. Run jobagent init first.", file=sys.stderr)
            return 1
        if args.command == "show-job":
            return _show_jobs(db_path, args.ids, load_filter_policy(args.config))
        if args.command == "misses":
            from jobagent.pipeline.misses import company_misses
            print("\n".join(company_misses(db_path, args.date)) or "No company-site exclusions recorded.")
            return 0
        if args.command == "audit-misses":
            from jobagent.pipeline.misses import audit_misses, miss_summary, recent_misses, recheck_summary
            if args.recent:
                if args.blind or args.summary:
                    parser.error("--blind and --summary require --date")
                print(recent_misses(db_path, args.config))
                return 0
            if args.summary:
                print(miss_summary(db_path, args.config, args.date))
                stages = read_stages(db_path, args.date)
                if sources := discovery_summary(stages):
                    print(sources)
                print(f"Deferred scoring · {len(deferred_scores(stages))}")
                if report := recheck_summary(db_path, args.config, args.date):
                    print(report)
                return 0
            print(audit_misses(db_path, args.config, args.date, args.profile or args.data_dir / "master_resume.yaml",
                               per_fit=args.per_fit, blind=args.blind))
            return 0
        if args.command == "audit-picks":
            from jobagent.pipeline.audit import audit_picks, audit_summary
            report = audit_picks(db_path, args.config, args.date, args.profile or args.data_dir / "master_resume.yaml",
                                 replay=args.replay, details=args.details, job_id=args.job_id, compare=args.compare_reasoning)
            print(json.dumps(audit_summary(report) if args.summary else report, indent=2, ensure_ascii=False))
            return int(any("replay_error" in item for item in report))
        upgrade_db_if_needed(db_path)
        if args.command == "contacts":
            from jobagent.pipeline.contacts import status
            if args.contracts:
                from jobagent.providers.contacts import contract_report
                for line in contract_report(db_path):
                    print(line)
                return 0
            for line in status(db_path):
                print(line)
            return 0
        if args.command == "applications":
            entries = applications.history(db_path)
            if args.csv:
                writer = csv.writer(sys.stdout)
                writer.writerow(["Logged", "Company or site", "Title", "URL"])
                for entry in entries:
                    writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v
                                     for v in (entry.date, entry.company, entry.title, entry.url)])
            else:
                print(f"Applications · {len(entries)}")
                for entry in entries:
                    print(" · ".join(v for v in (entry.date, entry.company, entry.title, entry.url) if v))
            return 0
        if args.command == "reviews":
            from jobagent.pipeline import reviews
            if args.port is not None and not args.interface:
                parser.error("--port requires --web or --interface")
            if args.interface:
                from jobagent import review_web
                review_web.configure(db_path, args.interface, args.port)
                return 0
            if args.export:
                for example in reviews.export(db_path, args.export):
                    print(json.dumps(example, ensure_ascii=False))
            else:
                if args.practice:
                    reviews.practice(db_path, args.config)
                if args.inventory:
                    print(reviews.inventory(db_path, args.config))
                for line in reviews.summary(db_path):
                    print(line)
            return 0
        if args.command == "ratings":
            with connect_db(db_path, read_only=True) as db:
                db.row_factory = sqlite3.Row
                for row in db.execute("""SELECT r.job_id,j.company,j.title,r.work,r.fit,r.rated_at,
                                                r.agent_work,r.agent_fit,j.raw_text
                                         FROM card_ratings r JOIN jobs j ON j.id=r.job_id ORDER BY r.rated_at"""):
                    record = {**dict(row), "source": "discord", "independent": False}
                    if not args.with_posting:
                        record.pop("raw_text")
                    print(json.dumps(record, ensure_ascii=False))
            return 0

        if args.command == "record-opening":
            job_id = himalayas.record_opening(db_path, args.url, args.opened)
            print(f"#{job_id} · opening date {args.opened} · used for recency and ordering")
            return 0

        if args.command == "verify-matches":
            _preview_matches(db_path, args.config, args.rechecked_on, near_misses=args.near_misses)
            return 0

        if args.command == "coverage":
            show_coverage(db_path, args.config, args.phrase)
            return 0
        if args.command == "filter":
            _filter(db_path, args.config, json_output=args.json)
            return 0

        if args.command == "triage":
            profile = args.profile or args.data_dir / "master_resume.yaml"
            now = datetime.now(UTC)
            summary = triage_database(
                db_path, args.config, profile, limit=args.limit, rescore=args.rescore, all_eligible=args.all,
                rechecks_only=args.recheck_misses, now=now,
            )
            if not summary.failed and args.limit is None and not args.recheck_misses:
                clear_scoring_failure(db_path, Schedule.load(args.config), now)
            for job_id, error in summary.failed:
                print(f"Job {job_id} could not be scored. {error}", file=sys.stderr)
            print(f"Nemotron queued {summary.queued}, saved {summary.scored} scores, failed {len(summary.failed)}. "
                  f"Deferred for length {summary.deferred}." + (" Nightly limit reached." if summary.capped else ""))
            if args.recheck_misses:
                _preview_matches(db_path, args.config, near_misses=True)
            return int(bool(summary.failed))

        if args.command == "select":
            boards = load_boards(_board_config(db_path, args.boards))
            selection = select_daily(db_path, args.config, {board.name for board in boards})
            _show_picks(selection, json_output=args.json)
            return 0

        if args.command == "post":
            run_discord(db_path, args.config, once=args.once)
            return 0

        counts = database_counts(db_path)
        print(f"Database schema v{SCHEMA_VERSION} at {db_path}")
        for table, count in counts.items():
            print(f"  {table:<12} {count}")
        with connect_db(db_path, read_only=True) as conn:
            latest = conn.execute("SELECT MAX(run_date) FROM runs WHERE kind IN ('local','fetch')").fetchone()[0]
            if latest:
                print(f"Scheduled run for {latest}")
                rows = conn.execute(
                    "SELECT kind, status, counts, error FROM runs WHERE run_date=? ORDER BY id", (latest,),
                )
                for kind, status, details, error in rows:
                    if kind == "health":
                        print(f"  {json.loads(details)['summary']}")
                    else:
                        info = json.loads(details)
                        timing = ""
                        if "scoring_ms" in info:
                            timing = f" · {info['scoring_ms']/1000:.1f}s scoring · {info.get('calls', 0)} model calls"
                        print(f"  {kind:<8} {status}{timing}" + (f" · {error}" if error else ""))
    except (OSError, sqlite3.Error, DatabaseSchemaError, LocalModelError, ValueError) as error:
        print(f"jobagent could not {args.command} {db_path}. {error}", file=sys.stderr)
        return 1
    return 0


@company_sites.verification_pass()
def _preview_matches(db_path, config, day=None, *, near_misses=False):
    from jobagent.pipeline.gaps import gap_description
    from jobagent.pipeline.misses import link_summary, recheck_summary
    from jobagent.pipeline.selection import preview_verified, selection_rules, verified_near_misses, verify_finalists

    # Long model runs can outlast a status check made at the start of triage.
    policy = load_filter_policy(config)
    verify_finalists(db_path, policy, selection_rules(config), datetime.now(UTC))
    if report := recheck_summary(db_path, config, day):
        print(report)
    blocked = []
    rows = preview_verified(db_path, config, blocked_links=blocked)
    for row in blocked:
        print(f"#{row['id']} · excluded · {link_summary(row['availability_status'], row['link_reason'], row['site_status'])}")
    label = "job" if len(rows) == 1 else "jobs"
    def uncertain(row):
        return row["site_status"] == "unknown" or row["site_status"] is None and row["availability_status"] == "unverified"
    unconfirmed = sum(uncertain(row) for row in rows)
    summary = f"{len(rows)} {label} ({unconfirmed} unconfirmed)" if unconfirmed else f"{len(rows)} verified {label}"
    print(f"{summary} available for open slots. Preview only. No reservations or Discord messages.")
    stretches = []
    if near_misses:
        skipped = []
        stretches = verified_near_misses(db_path, config, blocked_links=skipped)
        for job_id, status in skipped:
            print(f"#{job_id} · excluded · link {status}")
        label = "unconfirmed" if any(uncertain(row) for row in stretches) else "verified"
        print(f"Separate review · {len(stretches)} {label} stretch")
    for row in rows + stretches:
        place = policy.display_location(row["location"], row["raw_text"], row["work_mode"])
        text = (f"#{row['id']} · {display_label(row['company'])} · {display_label(row['title'])} · {place or 'Location unspecified'} · "
                f"work {row['work_alignment']}/10 · fit {row['fit']}/10")
        if "match" in (assessment := json.loads(row["assessment"])):
            text += f" · match {assessment['match']:.1%}"
        if uncertain(row):
            text += " · Opening unconfirmed"
        if row in stretches:
            gap = gap_description(row) if policy.notes == "model" else None
            text += " · Stretch · " + (gap or "Fit is one point below the cutoff.")
        credit = "Source: Himalayas · " if row["source"] == "himalayas" else ""
        if credit:
            stamp = row["posted_at"] or "unknown"
            text += (f" · opened {stamp}" if len(stamp) == 10 else
                     f" · feed update at discovery {stamp[:10]} · original date unknown")
        for line in (text, credit + (row["company_url"] or row["url"])):
            print("".join(c for c in line if c.isprintable()))


def _show_jobs(db_path, job_ids, policy):
    # Source descriptions are untrusted. Keep paragraphs but not terminal escape codes.
    missing = False
    with connect_db(db_path, read_only=True) as db:
        for job_id in dict.fromkeys(job_ids):
            row = db.execute("SELECT display_label(company), display_label(title), location, url, raw_text FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                print(f"No saved job #{job_id}.", file=sys.stderr)
                missing = True
                continue
            company, title, location, url, body = row
            location = policy.display_location(location, body)
            text = f"#{job_id} · {company} · {title}\n{location or 'Location unspecified'}\n{url}\n\n{body}\n"
            print("".join(c if c == "\n" or c.isprintable() else " " for c in text))
    return int(missing)


def _positive_int(value: str) -> int:
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("Enter a positive integer.")
    return count


def _board_config(db_path: Path, override: Path | None) -> Path:
    if override is not None:
        return override
    custom = db_path.with_name("companies.yaml")
    return custom if custom.exists() else Path("sample_data/public_boards.yaml")


def _fetch(db_path: Path, board_config: Path | None, config: Path, source: str) -> int:
    feeds = load_boards(_board_config(db_path, board_config)) if source in ("all", "boards") else []
    if feeds and board_config is None:
        day = Schedule.load(config).cycle(datetime.now(UTC))
        feeds = boards_for_night(db_path, feeds, nightly_board_limit(config), day)
    if source in ("all", "hiringcafe"):
        feeds.extend(cafe_feeds(config))
    if source in ("all", "himalayas"):
        feeds.extend(himalayas.feeds_for(config))
    if source in ("all", "nextplay"):
        feeds.extend(nextplay.feeds_for(db_path, config))
        if source == "nextplay" and not feeds:
            raise ValueError(f"Enable nextplay.enabled. {nextplay_auth.LOGIN}")
    if not feeds:
        if source == "boards":
            print("All employer board slots for this search night have been allocated.")
            return 0
        raise ValueError(f"Enable {source}.enabled in the fetch configuration.")
    results = fetch_sources(db_path, feeds)

    for result in results:
        if isinstance(result.board, HiringCafeFeed):
            name = result.board.name
            print(f"HiringCafe completed {result.searches}/{len(result.board.searches)} searches, "
                  f"{result.hits} results, {result.distinct_ids} distinct IDs, "
                  f"{result.fetched} descriptions checked, {result.pending} IDs waiting, "
                  f"{result.requests_today} HTTP requests used today (daily limit {MAX_REQUESTS_PER_DAY})")
            print(f"  Among these IDs, {result.first_seen_that_day} first seen on {result.board.searches[0].day}, "
                  f"{result.distinct_ids - result.first_seen_that_day} seen on an earlier day.")
            if result.budget_deferred:
                print("Further HiringCafe requests deferred for this search day.")
        elif isinstance(result.board, himalayas.HimalayasFeed):
            name = result.board.name
            print(f"Himalayas downloaded {result.searches} pages. Run jobagent coverage for saved page positions.")
            if result.budget_deferred:
                print("Further Himalayas pages deferred to the next daily allowance.")
        elif isinstance(result.board, nextplay.Feed):
            name = result.board.name
            print(f"Next Play today · {result.searches} pages · {result.distinct_ids} distinct IDs · "
                  f"{result.first_seen_that_day} first seen today · {result.requests_today} MCP requests")
            screened = (f"{result.new_eligible} passed local filters" if result.inserted
                        else "no new jobs to screen")
            print(f"This fetch · {result.pages_added} new search pages · {result.inserted} new jobs · "
                  f"{screened} · {result.pending} waiting for details")
            if result.budget_deferred:
                print("Further Next Play requests deferred by the allowance or a cooldown.")
        else:
            name = f"{result.board.name} ({result.board.ats})"
        if result.error is not None:
            print(f"{name} failed with {result.error} · inserted {result.inserted}", file=sys.stderr)
            continue
        print(
            f"{name} fetched {result.fetched}, inserted {result.inserted}, "
            f"duplicates {result.duplicates}, malformed {result.malformed}"
            + (f", unavailable {result.unavailable}" if result.unavailable else ""),
        )
    inserted = sum(result.inserted for result in results)
    duplicates = sum(result.duplicates for result in results)
    failed = sum(result.error is not None for result in results)
    label = "boards" if source == "boards" else "sources"
    print(f"Total inserted {inserted}, duplicates {duplicates}, failed {label} {failed}")
    return int(failed > 0)


def _filter(db_path: Path, config_path: Path, *, json_output: bool) -> None:
    policy = load_filter_policy(config_path)
    decisions = filter_database(db_path, policy)
    eligible = [decision for decision in decisions if decision.eligible]
    rejected = Counter(decision.reason for decision in decisions if not decision.eligible)
    if json_output:
        print(json.dumps({
            "scanned": len(decisions),
            "eligible": len(eligible),
            "rejected": rejected,
            "jobs": [
                {
                    "id": decision.job.id,
                    "company": decision.job.posting.company,
                    "title": decision.job.posting.title,
                    "url": decision.job.posting.url,
                    "reason": decision.reason,
                    "tracks": decision.tracks,
                    "location": policy.display_location(decision.job.posting.location, decision.job.posting.raw_text),
                    "location_status": decision.location_status,
                    "match_source": decision.match_source,
                    "ats": decision.ats,
                    "effort": decision.effort,
                    "pay": decision.pay_label,
                }
                for decision in decisions
            ],
        }, ensure_ascii=False))
        return

    print(f"Checked {len(decisions)} postings, {len(eligible)} eligible for triage.")
    for reason, count in sorted(rejected.items()):
        print(f"  {reason.replace('_', ' ')} {count}")
    for decision in eligible:
        posting = decision.job.posting
        tracks = ", ".join(track.upper() for track in decision.tracks)
        location_status = decision.location_status.replace("_", " ")
        print(f"  {decision.job.id}  {display_label(posting.company)} — {display_label(posting.title)} [{tracks}]")
        if decision.pay_label:
            print(f"      {decision.pay_label}")
        print(f"      {policy.display_location(posting.location, posting.raw_text) or 'Location missing'} ({location_status}), {decision.ats}, {decision.effort} effort")
        print(f"      {'Source: Himalayas · ' if posting.source == 'himalayas' else ''}{posting.url}")


def _show_picks(selection: DailySelection, *, json_output: bool) -> None:
    if json_output:
        print(json.dumps(asdict(selection), ensure_ascii=False))
        return
    print(f"Daily picks for {selection.date}")
    if selection.ranking:
        print(f"  {selection.ranking}")
    if not selection.picks:
        print("  No qualifying picks today.")
    for pick in selection.picks:
        print(f"  {pick.rank}. {pick.company} — {pick.title} [{pick.track.upper()}]")
        if pick.age_label:
            print(f"      {pick.age_label}")
        if pick.market_label:
            print(f"      {pick.market_label}")
        if pick.work_alignment is None:
            print(f"      Saved fit {pick.fit}/10")
        else:
            print(f"      Work alignment {pick.work_alignment}/10 · Resume fit {pick.fit}/10")
        print(f"      {pick.location or 'Location missing'}, {pick.ats}, {pick.effort} effort")
        if pick.pay_label:
            print(f"      {pick.pay_label}")
        print(f"      {pick.reason}")
        for quote in pick.evidence:
            print(f"      “{quote}”")
        print(f"      {'Source: Himalayas · ' if pick.source == 'himalayas' else ''}{pick.url}")
    if selection.shortfall is not None:
        counts = selection.shortfall
        print(
            f"  Other recent scores in your tracks and locations below the cutoffs "
            f"(work {counts.minimum_work_alignment}/10, fit {counts.minimum_resume_fit}/10)"
            + (f" · secondary markets require work {counts.secondary_alignment}/10" if counts.secondary_alignment else "") + "\n"
            f"    Fit only {counts.below_fit_only} · Work alignment only {counts.below_alignment_only} "
            f"· Both {counts.below_both}"
        )
