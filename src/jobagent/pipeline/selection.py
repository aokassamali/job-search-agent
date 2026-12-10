from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jobagent.db import check_schema, connect_db
from jobagent.pipeline.filters import Effort, application_effort, load_filter_policy, posting_timestamp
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
    )
    SELECT jobs.*, score.track, score.fit, score.work_mode, score.reason, score.evidence
    FROM jobs
    JOIN latest_scores AS score ON score.job_id = jobs.id AND score.score_order = 1
"""
_SAVED_PICKS = """
    SELECT jobs.*, picks.track, picks.discord_message_id,
           score.fit, score.work_mode, score.reason, score.evidence
    FROM picks
    JOIN jobs ON jobs.id = picks.job_id
    JOIN job_scores AS score ON score.rowid = (
        SELECT candidate.rowid
        FROM job_scores AS candidate
        WHERE candidate.job_id = picks.job_id AND candidate.track = picks.track
        ORDER BY julianday(candidate.scored_at) DESC, candidate.rowid DESC
        LIMIT 1
    )
    WHERE picks.pick_date = ?
      AND (? OR NOT EXISTS (
          SELECT 1 FROM feedback WHERE feedback.job_id = jobs.id AND action IN ('skip', 'applied')
      ))
    ORDER BY picks.rank
"""


@dataclass(frozen=True)
class Pick:
    job_id: int
    company: str
    title: str
    url: str
    location: str | None
    work_mode: str | None
    track: str
    fit: int
    ats: str
    effort: Effort
    reason: str
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class DailySelection:
    date: str
    picks: dict[str, Pick | None]


def select_daily(
    db_path: Path,
    config_path: Path,
    target_companies: set[str],
    *,
    now: datetime | None = None,
) -> DailySelection:
    policy = load_filter_policy(config_path)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    settings = config["selection"]
    min_fit = _integer_setting(settings, "minimum_fit", 4, 1, 5)
    keep_days = _integer_setting(settings, "unshown_retention_days", 14, 1, 3650)
    max_picks = _integer_setting(settings, "max_daily_picks", 3, 1, 3)
    _integer_setting(settings, "max_picks_per_track", 1, 1, 1)
    current = now if now is not None else datetime.now(UTC)
    pick_date = _pick_date(config, current)
    cutoff = (current - timedelta(days=keep_days)).isoformat()
    target_names = {words(company) for company in target_companies}
    tracks = tuple(track.name for track in policy.tracks)
    slots = dict.fromkeys(tracks)

    with connect_db(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        check_schema(connection)
        connection.row_factory = sqlite3.Row
        occupied = {
            row["track"] for row in connection.execute("SELECT track FROM picks WHERE pick_date = ?", (pick_date,))
        }
        remaining = max_picks - len(occupied)
        if remaining > 0:
            candidates = connection.execute(
                _SCORED_JOBS + """
                WHERE score.track IN ('da', 'ds', 'mle') AND score.fit >= ?
                  AND julianday(score.scored_at) >= julianday(?)
                  AND NOT EXISTS (SELECT 1 FROM picks WHERE picks.job_id = jobs.id)
                  AND NOT EXISTS (SELECT 1 FROM feedback WHERE feedback.job_id = jobs.id)
                """,
                (min_fit, cutoff),
            )
            best = {}
            for row in sorted(candidates, key=lambda item: _rank_key(item, target_names)):
                track = row["track"]
                if track in occupied or track in best:
                    continue
                location_status = classify_location(row["location"], row["raw_text"], policy.radius_miles)
                if location_status in {"within_radius", "us_remote"}:
                    best[track] = row["id"]
            for rank, track in enumerate(tracks, start=1):
                if remaining and track in best:
                    connection.execute(
                        "INSERT INTO picks (job_id, pick_date, track, rank) VALUES (?, ?, ?, ?)",
                        (best[track], pick_date, track, rank),
                    )
                    remaining -= 1

        for row in connection.execute(_SAVED_PICKS, (pick_date, False)):
            pick = _as_pick(row)
            slots[pick.track] = pick
    return DailySelection(pick_date, slots)


def read_daily_picks(
    db_path: Path,
    config_path: Path,
    *,
    now: datetime | None = None,
) -> tuple[DailySelection, dict[int, str]]:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    pick_date = _pick_date(config, now if now is not None else datetime.now(UTC))
    picks: dict[str, Pick | None] = dict.fromkeys(track.name for track in load_filter_policy(config_path).tracks)
    messages = {}
    with connect_db(db_path, read_only=True) as connection:
        check_schema(connection)
        connection.row_factory = sqlite3.Row
        for row in connection.execute(_SAVED_PICKS, (pick_date, True)):
            pick = _as_pick(row)
            picks[pick.track] = pick
            if row["discord_message_id"] is not None:
                messages[pick.job_id] = row["discord_message_id"]
    return DailySelection(pick_date, picks), messages


def _pick_date(config: dict, current: datetime) -> str:
    try:
        zone = ZoneInfo(config.get("schedule", {}).get("timezone", "America/Los_Angeles"))
    except (ValueError, TypeError, AttributeError, ZoneInfoNotFoundError) as error:
        raise ValueError("Set schedule.timezone to a valid timezone.") from error
    return current.astimezone(zone).date().isoformat()


def _integer_setting(settings: dict, name: str, default: int, lower: int, upper: int) -> int:
    value = settings.get(name, default)
    if type(value) is not int or not lower <= value <= upper:
        requirement = f"equal {lower}" if lower == upper else f"be an integer from {lower} to {upper}"
        raise ValueError(f"selection.{name} must {requirement}.")
    return value


def _rank_key(row: sqlite3.Row, target_names: set[str]) -> tuple[int, int, float, bool, int]:
    _, effort = application_effort(row["url"], row["ats"] or row["source"])
    posted = posting_timestamp(row["posted_at"], row["first_seen_at"])
    recency = -posted.timestamp() if posted else float("inf")
    return -row["fit"], _EFFORT_ORDER[effort], recency, words(row["company"]) not in target_names, row["id"]


def _as_pick(row: sqlite3.Row) -> Pick:
    ats, effort = application_effort(row["url"], row["ats"] or row["source"])
    return Pick(
        row["id"], row["company"], row["title"], row["url"], row["location"], row["work_mode"],
        row["track"], row["fit"], ats, effort, row["reason"], tuple(json.loads(row["evidence"])),
    )
