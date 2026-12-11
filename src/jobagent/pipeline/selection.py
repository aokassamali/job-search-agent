from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3

from jobagent.db import PICK_BLOCKS_RESELECTION, SCORE_REVISION, StoredJob, check_schema, connect_db, serialized_stage
from jobagent.pipeline.filters import (
    Effort, FilterPolicy, application_effort, evaluate_job, load_filter_policy,
    posting_timestamp,
)
from jobagent.pipeline.normalize import Job
from jobagent.pipeline.pay import assess_salary
from jobagent.pipeline.ranking import ranking_note, reserve_review, review_input, run_review, trace_review
from jobagent.pipeline.titles import words
from jobagent.providers.shortlist import ReviewSettings


_EFFORT_ORDER = {"low": 0, "unknown": 1, "high": 2}
_SCORED_JOBS = """
    WITH latest_scores AS (
        SELECT job_scores.*,
               ROW_NUMBER() OVER (
                   PARTITION BY job_id ORDER BY julianday(scored_at) DESC, rowid DESC
               ) AS score_order
        FROM job_scores
        WHERE work_alignment IS NOT NULL AND score_revision = :revision
    )
    SELECT jobs.*, score.track, score.fit, score.work_alignment,
           score.work_mode, score.reason, score.evidence, score.years_required
    FROM jobs
    JOIN latest_scores AS score ON score.job_id = jobs.id AND score.score_order = 1
"""
_SAVED_PICKS = """
    SELECT jobs.*, picks.track, picks.rank, picks.discord_message_id,
           score.fit, score.work_alignment, score.work_mode, score.reason, score.evidence, score.years_required
    FROM picks
    JOIN jobs ON jobs.id = picks.job_id
    JOIN job_scores AS score ON score.rowid = (
        SELECT candidate.rowid
        FROM job_scores AS candidate
        WHERE candidate.job_id = picks.job_id AND candidate.track = picks.track
          AND candidate.score_revision = picks.score_revision
        ORDER BY julianday(candidate.scored_at) DESC, candidate.rowid DESC
        LIMIT 1
    )
    WHERE picks.pick_date = ? AND picks.score_revision = ?
      AND (? OR NOT EXISTS (
          SELECT 1 FROM feedback WHERE feedback.job_id = jobs.id AND action IN ('skip', 'applied')
      ))
    ORDER BY picks.rank
"""


@dataclass(frozen=True)
class Pick:
    job_id: int
    rank: int
    company: str
    title: str
    url: str
    location: str | None
    work_mode: str | None
    track: str
    fit: int
    work_alignment: int | None
    ats: str
    effort: Effort
    reason: str
    evidence: tuple[str, ...]
    source: str = ""
    pay_label: str | None = None


@dataclass(frozen=True)
class ScoreShortfall:
    minimum_work_alignment: int
    minimum_resume_fit: int
    below_alignment_only: int
    below_fit_only: int
    below_both: int


@dataclass(frozen=True)
class DailySelection:
    date: str
    picks: tuple[Pick, ...]
    shortfall: ScoreShortfall | None = None
    ranking: str | None = None


@dataclass(frozen=True)
class SelectionRules:
    fit: int
    alignment: int
    keep_days: int
    max_picks: int


def selection_rules(config_path: Path) -> SelectionRules:
    settings = json.loads(config_path.read_text(encoding="utf-8"))["selection"]
    scale = settings.get("score_scale", 5)  # Configs written before schema 5 use five-point cutoffs.
    if type(scale) is not int or scale not in (5, 10):
        raise ValueError("selection.score_scale must be 5 or 10.")
    multiplier = 10 // scale
    min_fit = multiplier * _integer_setting(
        settings, "minimum_resume_fit", settings.get("minimum_fit", 8 // multiplier), 1, scale,
    )
    min_alignment = multiplier * _integer_setting(settings, "minimum_work_alignment", 6 // multiplier, 1, scale)
    keep_days = _integer_setting(settings, "unshown_retention_days", 14, 1, 3650)
    max_picks = _integer_setting(settings, "max_daily_picks", 3, 1, 3)
    return SelectionRules(min_fit, min_alignment, keep_days, max_picks)


def selection_pool(
    connection: sqlite3.Connection, policy: FilterPolicy, rules: SelectionRules, now: datetime,
) -> tuple[list[int], list[sqlite3.Row], ScoreShortfall | None, set[int]]:
    """Find open ranks, eligible scores, shortfalls and undelivered reservations to release."""
    connection.row_factory = sqlite3.Row
    pick_date = policy.pick_date(now)
    cutoff = (now - timedelta(days=rules.keep_days)).isoformat()
    posting_cutoff = now - timedelta(days=policy.max_age_days)
    tracks = {track.name for track in policy.tracks}
    release = {
        row["id"] for row in connection.execute(_SAVED_PICKS, (pick_date, SCORE_REVISION, True))
        if row["discord_message_id"] is None and not _passes_filters(row, policy, posting_cutoff)
    }
    occupied = {
        row["rank"] for row in connection.execute(
            "SELECT rank, job_id FROM picks WHERE pick_date = ? AND score_revision = ?", (pick_date, SCORE_REVISION),
        ) if row["job_id"] not in release
    }
    remaining = max(0, rules.max_picks - len(occupied))
    available = [rank for rank in range(1, rules.max_picks + 1) if rank not in occupied][:remaining]
    shortfall = None
    qualified = []
    if available:
        candidates = connection.execute(
            _SCORED_JOBS + f"""
            WHERE julianday(score.scored_at) >= julianday(:cutoff)
              AND (jobs.expires_at IS NULL OR jobs.expires_at > :now)
              AND NOT EXISTS (SELECT 1 FROM picks WHERE picks.job_id = jobs.id AND {PICK_BLOCKS_RESELECTION})
              AND NOT EXISTS (SELECT 1 FROM feedback WHERE feedback.job_id = jobs.id)
            """,
            {"revision": SCORE_REVISION, "cutoff": cutoff, "pick_date": pick_date, "now": now.timestamp()},
        )
        below_alignment = below_fit = below_both = 0
        for row in candidates:
            if row["track"] not in tracks or not _passes_filters(row, policy, posting_cutoff):
                continue
            low_work, low_fit = row["work_alignment"] < rules.alignment, row["fit"] < rules.fit
            if low_work and low_fit:
                below_both += 1
            elif low_work:
                below_alignment += 1
            elif low_fit:
                below_fit += 1
            else:
                qualified.append(row)
        if len(qualified) < len(available):
            shortfall = ScoreShortfall(rules.alignment, rules.fit, below_alignment, below_fit, below_both)
    return available, qualified, shortfall, release


def _passes_filters(row: sqlite3.Row, policy: FilterPolicy, cutoff: datetime) -> bool:
    posting = Job(**{f.name: row[f.name] for f in fields(Job)})
    stored = StoredJob(row["id"], posting, row["first_seen_at"], False)
    return evaluate_job(stored, policy, cutoff=cutoff, scored_years=row["years_required"]).eligible


@serialized_stage
def select_daily(
    db_path: Path,
    config_path: Path,
    target_companies: set[str],
    *,
    now: datetime | None = None,
) -> DailySelection:
    policy = load_filter_policy(config_path)
    rules = selection_rules(config_path)
    reviewer = ReviewSettings.load(config_path)
    current = now if now is not None else datetime.now(UTC)
    pick_date = policy.pick_date(current)
    target_names = {words(company) for company in target_companies}
    with connect_db(db_path) as connection:
        def finalists():
            available, qualified, shortfall, release = selection_pool(connection, policy, rules, current)
            qualified.sort(key=lambda item: _rank_key(item, target_names))
            return available, qualified[:len(available)], shortfall, release

        connection.execute("BEGIN IMMEDIATE")
        check_schema(connection)
        available, rows, shortfall, release = finalists()
        for backend in reviewer.providers:
            if len(rows) < 2:
                break
            request = review_input(rows, policy, target_names, backend)
            call_day = policy.pick_date(datetime.now(UTC))
            review_id, outcome, order = reserve_review(connection, backend, reviewer.daily_limit, request, pick_date, call_day)
            if outcome == "pending":
                connection.commit()  # Let feedback, fetch, and triage write during inference.
                outcome, order, latency = run_review(backend, request)
                connection.execute("BEGIN IMMEDIATE")
                available, rows, shortfall, release = finalists()
                if review_input(rows, policy, target_names, backend) != request:
                    outcome = "finalists changed during review"
                connection.execute("""
                    UPDATE shortlist_reviews SET outcome=?, ranked_ids=?, latency_ms=? WHERE id=?
                """, (outcome, json.dumps(order) if outcome == "ranked" else None, latency, review_id))
                trace_review(db_path, backend, request, outcome, order, latency)
            if outcome == "ranked":
                rows.sort(key=lambda row: order.index(row["id"]))
                break
            if outcome in ("daily call limit reached", "finalists changed during review"):
                break

        connection.executemany("DELETE FROM picks WHERE job_id = ? AND discord_message_id IS NULL", ((i,) for i in release))
        for rank, row in zip(available, rows):
            connection.execute(
                """
                INSERT INTO picks (job_id, pick_date, track, rank, score_revision) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (job_id) DO UPDATE SET
                    track = excluded.track, rank = excluded.rank, score_revision = excluded.score_revision
                WHERE picks.pick_date = excluded.pick_date AND picks.score_revision < excluded.score_revision
                """,
                (row["id"], pick_date, row["track"], rank, SCORE_REVISION),
            )

        picks = tuple(_as_pick(row, policy) for row in connection.execute(_SAVED_PICKS, (pick_date, SCORE_REVISION, False)))
        return DailySelection(pick_date, picks, shortfall, ranking_note(connection, pick_date))


def read_daily_picks(
    db_path: Path,
    config_path: Path,
    *,
    now: datetime | None = None,
) -> tuple[DailySelection, dict[int, str]]:
    policy = load_filter_policy(config_path)
    current = now if now is not None else datetime.now(UTC)
    pick_date = policy.pick_date(current)
    cutoff = current - timedelta(days=policy.max_age_days)
    with connect_db(db_path, read_only=True) as connection:
        check_schema(connection)
        connection.row_factory = sqlite3.Row
        rows = connection.execute(_SAVED_PICKS, (pick_date, SCORE_REVISION, True)).fetchall()
        picks = tuple(_as_pick(row, policy) for row in rows if row["discord_message_id"] is not None or _passes_filters(row, policy, cutoff))
        messages = {row["id"]: row["discord_message_id"] for row in rows if row["discord_message_id"] is not None}
        return DailySelection(pick_date, picks, ranking=ranking_note(connection, pick_date)), messages


def _integer_setting(settings: dict, name: str, default: int, lower: int, upper: int) -> int:
    value = settings.get(name, default)
    if type(value) is not int or not lower <= value <= upper:
        requirement = f"equal {lower}" if lower == upper else f"be an integer from {lower} to {upper}"
        raise ValueError(f"selection.{name} must {requirement}.")
    return value


def _rank_key(row: sqlite3.Row, target_names: set[str]) -> tuple[float, int, int, int, bool, int]:
    _, effort = application_effort(row["url"], row["ats"] or row["source"])
    return (
        -posting_recency(row["posted_at"], row["first_seen_at"]), -(row["work_alignment"] + row["fit"]), -row["fit"], _EFFORT_ORDER[effort],
        words(row["company"]) not in target_names, row["id"],
    )


def posting_recency(posted_at: str | None, first_seen_at: str) -> float:
    posted = posting_timestamp(posted_at, first_seen_at)
    return posted.timestamp() if posted else float("-inf")


def _as_pick(row: sqlite3.Row, policy: FilterPolicy) -> Pick:
    ats, effort = application_effort(row["url"], row["ats"] or row["source"])
    pay_label = assess_salary(row["salary_bands"], row["raw_text"], policy.minimum_annual_base_usd,
                              policy.markets, row["location"] or "")[1] if policy.minimum_annual_base_usd else None
    return Pick(
        row["id"], row["rank"], row["company"], row["title"], row["url"], row["location"], row["work_mode"],
        row["track"], row["fit"], row["work_alignment"], ats, effort, row["reason"], tuple(json.loads(row["evidence"])), row["source"], pay_label,
    )
