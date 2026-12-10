from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3

from jobagent.db import PICK_BLOCKS_RESELECTION, SCORE_REVISION, check_schema, connect_db
from jobagent.pipeline.descriptions import exceeds_experience_limit
from jobagent.pipeline.filters import (
    Effort, FilterPolicy, application_effort, experience_ceiling, load_filter_policy, posting_expired,
    posting_timestamp, schedule_timezone,
)
from jobagent.pipeline.locations import classify_location
from jobagent.pipeline.titles import words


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
        if _unpostable(row, policy.maximum_required_years, now)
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
            if row["track"] not in tracks or posting_expired(row["posted_at"], row["first_seen_at"], posting_cutoff, policy.timezone):
                continue
            location_status = classify_location(row["location"], row["raw_text"], policy.radius_miles)
            if location_status not in {"within_radius", "us_remote"}:
                continue
            if exceeds_experience_limit(row["raw_text"], policy.maximum_required_years, row["years_required"]):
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


def _unpostable(row: sqlite3.Row, ceiling: float, now: datetime) -> bool:
    closed = row["expires_at"] is not None and row["expires_at"] <= now.timestamp()
    return row["discord_message_id"] is None and (closed or exceeds_experience_limit(row["raw_text"], ceiling, row["years_required"]))


def select_daily(
    db_path: Path,
    config_path: Path,
    target_companies: set[str],
    *,
    now: datetime | None = None,
) -> DailySelection:
    policy = load_filter_policy(config_path)
    rules = selection_rules(config_path)
    current = now if now is not None else datetime.now(UTC)
    pick_date = policy.pick_date(current)
    target_names = {words(company) for company in target_companies}
    with connect_db(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        check_schema(connection)
        available, qualified, shortfall, release = selection_pool(connection, policy, rules, current)
        connection.executemany("DELETE FROM picks WHERE job_id = ? AND discord_message_id IS NULL", ((i,) for i in release))
        if available:
            qualified.sort(key=lambda item: _rank_key(item, target_names))
            for rank, row in zip(available, qualified):
                connection.execute(
                    """
                    INSERT INTO picks (job_id, pick_date, track, rank, score_revision) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (job_id) DO UPDATE SET
                        track = excluded.track, rank = excluded.rank, score_revision = excluded.score_revision
                    WHERE picks.pick_date = excluded.pick_date AND picks.score_revision < excluded.score_revision
                    """,
                    (row["id"], pick_date, row["track"], rank, SCORE_REVISION),
                )

        picks = tuple(_as_pick(row) for row in connection.execute(_SAVED_PICKS, (pick_date, SCORE_REVISION, False)))
    return DailySelection(pick_date, picks, shortfall)


def read_daily_picks(
    db_path: Path,
    config_path: Path,
    *,
    now: datetime | None = None,
) -> tuple[DailySelection, dict[int, str]]:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    ceiling = experience_ceiling(config)
    current = now if now is not None else datetime.now(UTC)
    pick_date = current.astimezone(schedule_timezone(config)).date().isoformat()
    with connect_db(db_path, read_only=True) as connection:
        check_schema(connection)
        connection.row_factory = sqlite3.Row
        rows = connection.execute(_SAVED_PICKS, (pick_date, SCORE_REVISION, True)).fetchall()
        picks = tuple(_as_pick(row) for row in rows if not _unpostable(row, ceiling, current))
        messages = {row["id"]: row["discord_message_id"] for row in rows if row["discord_message_id"] is not None}
    return DailySelection(pick_date, picks), messages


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


def _as_pick(row: sqlite3.Row) -> Pick:
    ats, effort = application_effort(row["url"], row["ats"] or row["source"])
    return Pick(
        row["id"], row["rank"], row["company"], row["title"], row["url"], row["location"], row["work_mode"],
        row["track"], row["fit"], row["work_alignment"], ats, effort, row["reason"], tuple(json.loads(row["evidence"])), row["source"],
    )
