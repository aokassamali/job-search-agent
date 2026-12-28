from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3

from jobagent.db import (
    PICK_BLOCKS_RESELECTION, SCORE_REVISION, StoredJob, check_schema, connect_db, no_decision, reservation_time,
    serialized_stage,
)
from jobagent.pipeline import availability, company_sites, exclusions
from jobagent.pipeline.discovery import import_cached
from jobagent.pipeline.duplicates import Openings
from jobagent.pipeline.filters import (
    Effort, FilterPolicy, StretchRule, TitleExclusions, stretch_rule, application_effort, evaluate_job,
    integer_setting, load_filter_policy, score_cutoffs,
)
from jobagent.pipeline.freshness import row_age
from jobagent.pipeline.gaps import gap_description
from jobagent.pipeline.us_locations import resolve_us
from jobagent.pipeline.normalize import Job, display_label
from jobagent.pipeline.qualifications import selection_block
from jobagent.pipeline.recruiters import recruiter_evidence
from jobagent.pipeline.ranking import ranking_note, reserve_review, review_input, run_review, trace_review
from jobagent.pipeline.titles import words
from jobagent.release import RELEASED, SECOND_LOOK, untracked_application
from jobagent.providers.shortlist import ReviewSettings


_EFFORT_ORDER = {"low": 0, "unknown": 1, "high": 2}
_SCORED_JOBS = f"""
    WITH latest_scores AS (
        SELECT job_scores.*,
               ROW_NUMBER() OVER (
                   PARTITION BY job_id ORDER BY julianday(scored_at) DESC, rowid DESC
               ) AS score_order
        FROM job_scores
        WHERE work_alignment IS NOT NULL AND score_revision = :revision
    )
    SELECT jobs.*, released.first_shown, NULL AS reserved_at, score.track, score.fit, score.work_alignment,
           score.work_mode, score.reason, score.evidence, score.assessment, score.years_required, score.scored_at,
           av.status AS availability_status, av.retry_after, av.reason AS link_reason, av.destination,
           cs.status AS site_status, cs.expires AS site_expires, cs.posting AS company_url,
           EXISTS(SELECT 1 FROM latest_decisions WHERE job_id=jobs.id AND (action IN ('skip','applied') OR reopened)) AS acted
    FROM jobs
    LEFT JOIN company_checks cs ON cs.job_id=jobs.id AND cs.url=jobs.url
    LEFT JOIN job_availability av ON av.job_id=jobs.id AND av.url=jobs.url
    JOIN latest_scores AS score ON score.job_id = jobs.id AND score.score_order = 1
    LEFT JOIN {RELEASED} released ON released.job_id=jobs.id
"""
_SAVED_PICKS = f"""
    SELECT jobs.*, released.first_shown, picks.track, score.track AS latest_track, picks.rank, picks.delivered_at,
           {reservation_time("picks")},
           picks.job_id IN (SELECT value FROM json_each((
               SELECT verify_ids FROM shortlist_reviews r
               WHERE r.pick_date=picks.pick_date AND r.score_revision=picks.score_revision
                 AND r.outcome='ranked' AND picks.job_id IN (SELECT value FROM json_each(r.ranked_ids))
               ORDER BY r.id DESC LIMIT 1
           ))) AS review_flag,
           score.fit, score.work_alignment, score.work_mode, score.reason, score.evidence, score.assessment, score.years_required, score.scored_at,
           av.status AS availability_status, av.retry_after, av.reason AS link_reason, av.destination,
           cs.status AS site_status, cs.expires AS site_expires, cs.posting AS company_url,
           EXISTS(SELECT 1 FROM latest_decisions WHERE job_id=jobs.id AND (action IN ('skip','applied') OR reopened)) AS acted
    FROM picks
    JOIN jobs ON jobs.id = picks.job_id
    LEFT JOIN {RELEASED} released ON released.job_id=jobs.id
    LEFT JOIN company_checks cs ON cs.job_id=jobs.id AND cs.url=jobs.url
    LEFT JOIN job_availability av ON av.job_id=jobs.id AND av.url=jobs.url
    JOIN job_scores AS score ON score.rowid = (
        SELECT candidate.rowid
        FROM job_scores AS candidate
        WHERE candidate.job_id = picks.job_id
          AND candidate.score_revision = picks.score_revision
        ORDER BY julianday(candidate.scored_at) DESC, candidate.rowid DESC
        LIMIT 1
    )
    WHERE picks.pick_date = ? AND picks.score_revision = ?
      AND (? OR NOT EXISTS (
          SELECT 1 FROM latest_decisions WHERE job_id = jobs.id AND (action IN ('skip', 'applied') OR reopened)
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
    market_label: str | None = None
    review_flag: bool = False
    age_label: str = ""
    outreach: bool = False


@dataclass(frozen=True)
class ScoreShortfall:
    minimum_work_alignment: int
    minimum_resume_fit: int
    below_alignment_only: int
    below_fit_only: int
    below_both: int
    secondary_alignment: int = 0
    one_below_fit: int = 0
    closed: int = 0
    unverified: int = 0
    not_listed: int = 0

    def explain(self) -> str:
        """Summarize the unshown pool, which can include scores from earlier nights."""
        parts = []
        if self.below_fit_only:
            parts.append(f"{self.below_fit_only} cleared work but missed fit "
                         f"({self.one_below_fit} at {self.minimum_resume_fit - 1}/10, need {self.minimum_resume_fit}/10)")
        if self.below_alignment_only:
            parts.append(f"{self.below_alignment_only} missed work only")
        if self.below_both:
            parts.append(f"{self.below_both} missed both")
        if self.closed or self.unverified:
            parts.append(f"Passed both · {self.closed} closed · {self.unverified} unverified")
        if self.not_listed:
            parts.append(f"{self.not_listed} not listed on the company's site")
        return "Recent unshown jobs · " + " · ".join(parts) if parts else ""


@dataclass(frozen=True)
class DailySelection:
    date: str
    picks: tuple[Pick, ...]
    shortfall: ScoreShortfall | None = None
    ranking: str | None = None
    stretches: tuple[Pick, ...] = ()


@dataclass(frozen=True)
class SelectionRules:
    fit: int
    alignment: int
    keep_days: int
    max_picks: int
    stretch: StretchRule


def selection_rules(config_path: Path) -> SelectionRules:
    settings = json.loads(config_path.read_text(encoding="utf-8"))["selection"]
    min_fit, min_alignment = score_cutoffs(settings)
    keep_days = integer_setting(settings, "unshown_retention_days", 14, 1, 3650)
    max_picks = integer_setting(settings, "max_daily_picks", 3, 1, 3)
    return SelectionRules(min_fit, min_alignment, keep_days, max_picks, stretch_rule(settings))


def _blocked(text, assessment):
    return selection_block(text, json.loads(assessment))


def selection_pool(
    connection: sqlite3.Connection, policy: FilterPolicy, rules: SelectionRules, now: datetime, *, pick_date: str | None = None,
    blocked_links: list[sqlite3.Row] | None = None,
    near_misses: list[sqlite3.Row] | None = None,
    stretches: list[sqlite3.Row] | None = None,
) -> tuple[list[int], list[sqlite3.Row], ScoreShortfall | None, set[int]]:
    """Find open ranks, eligible scores, shortfalls and undelivered reservations to release."""
    connection.row_factory = sqlite3.Row
    pick_date = pick_date or policy.pick_date(now)
    cutoff = (now - timedelta(days=rules.keep_days)).isoformat()
    posting_cutoff = now - timedelta(days=policy.max_age_days)
    historical_end = None
    if pick_date != policy.pick_date(now):
        historical_end = (datetime.fromisoformat(pick_date).replace(tzinfo=policy.timezone) + timedelta(days=1)).isoformat()
    tracks = {track.name for track in policy.tracks}
    openings = Openings(connection)
    released = {row["job_id"] for row in connection.execute(f"SELECT job_id FROM {RELEASED}")}
    used = any(job in released for job, in connection.execute(
        "SELECT job_id FROM picks WHERE pick_date=? AND delivered_at IS NOT NULL", (pick_date,)))
    valid_pending = set()
    reconsider = []
    for row in connection.execute(_SAVED_PICKS, (pick_date, SCORE_REVISION, True)):
        if row["delivered_at"] is not None or not _reserved_eligible(row, policy, rules, now):
            continue
        if row["id"] in released:
            if used or not connection.execute(f"SELECT 1 WHERE {untracked_application('?1')}", (row["id"],)).fetchone():
                continue
        # A fallback reservation must still compete with newly confirmed jobs.
        # Later reservations can move up if an earlier one lost confirmation.
        if reconsider or _fallback(row, now):
            reconsider.append(row)
            continue
        if openings.add(row):
            if row["id"] in released:
                used = True
            valid_pending.add(row["id"])
    occupied, release = set(), set()
    for rank, job_id, delivered in connection.execute("""
        SELECT rank,job_id,delivered_at FROM picks WHERE pick_date=?
        AND (score_revision=? OR delivered_at IS NOT NULL)""", (pick_date, SCORE_REVISION)):
        if delivered is not None or job_id in valid_pending:
            occupied.add(rank)
        else:
            release.add(job_id)
    remaining = max(0, rules.max_picks - len(occupied))
    available = [rank for rank in range(1, rules.max_picks + 1) if rank not in occupied][:remaining]
    shortfall = None
    qualified = []
    if available or stretches is not None:
        barrier = connection.execute("""
            SELECT json_extract(counts,'$.incomplete_tiers') FROM runs WHERE kind='inference' AND run_date=?
        """, (pick_date,)).fetchone()
        unfinished = set(json.loads(barrier[0])) if barrier and barrier[0] else set()
        candidates = connection.execute(
            _SCORED_JOBS + f"""
            WHERE julianday(score.scored_at) >= julianday(:cutoff)
              AND (:historical_end IS NULL OR julianday(COALESCE(jobs.posted_at,jobs.first_seen_at)) < julianday(:historical_end))
              AND (jobs.expires_at IS NULL OR jobs.expires_at > :now)
              AND NOT EXISTS (SELECT 1 FROM picks WHERE picks.job_id = jobs.id AND {PICK_BLOCKS_RESELECTION})
              AND {no_decision("jobs.id")}
              AND (released.job_id IS NULL OR ({untracked_application("jobs.id")}))
              AND NOT EXISTS (SELECT 1 FROM stretch_picks WHERE job_id = jobs.id AND delivered_at IS NOT NULL)
              AND NOT EXISTS (SELECT 1 FROM picks WHERE job_id=jobs.id AND delivered_at IS NOT NULL)
            """,
            {"revision": SCORE_REVISION, "cutoff": cutoff, "pick_date": pick_date, "now": now.timestamp(), "historical_end": historical_end},
        )
        below_alignment = below_fit = below_both = 0
        one_below_fit = closed = unverified = not_listed = 0
        returning = [r for r in reconsider if r["first_shown"] and not used]
        qualified.extend(r for r in reconsider if not r["first_shown"])
        for row in candidates:
            if row["first_shown"] and used:
                continue
            if unfinished and seat_tier(row, now, policy.timezone) in unfinished:
                continue
            if row["track"] not in tracks or not _passes_filters(row, policy, posting_cutoff):
                continue
            if policy.posting_check(_blocked, row["raw_text"], row["assessment"]):
                continue
            low_work, low_fit = row["work_alignment"] < _work_floor(row, policy, rules), row["fit"] < rules.fit
            # Read-only shortfall diagnostics exclude blocked links. A real
            # stretch candidate can still be rescued by a company listing.
            checked = _ready(row, now) or (low_fit and stretches is None and availability.current_check(row, now))
            if (not checked and not low_work and (not low_fit or stretches is not None)
                    and company_sites.expired() and not availability.current_check(row, now)):
                continue
            if checked and not _link_ok(row, policy, now, stretch=low_fit):
                if not low_work and not low_fit:
                    if row["site_status"] == "not_listed":
                        not_listed += 1
                    else:
                        closed += row["availability_status"] == "closed"
                        unverified += row["availability_status"] == "unverified"
                    if blocked_links is not None:
                        blocked_links.append(row)
                continue
            if low_work and low_fit:
                below_both += 1
            elif low_work:
                below_alignment += 1
            elif low_fit:
                below_fit += 1
                one_below_fit += row["fit"] == rules.fit - 1
                if near_misses is not None and row["fit"] == rules.fit - 1:
                    near_misses.append(row)
                if stretches is not None and not row["first_shown"] and rules.stretch.accepts(row):
                    stretches.append(row)
            elif row["first_shown"]:
                returning.append(row)
            else:
                qualified.append(row)
        # A board copy must never bypass the one-seat rule, even when the
        # original is blocked, waiting for its score or already reserved.
        if released:
            returning = openings.unique(returning, now, policy.timezone)
            openings.include_released(connection)
        qualified = openings.unique(qualified, now, policy.timezone)
        if returning:
            qualified.append(min(returning, key=lambda r: _rank_key(r, set(), now, policy.timezone)))
        if stretches is not None:
            stretches[:] = openings.unique(stretches, now, policy.timezone)
        if len(qualified) < len(available):
            shortfall = ScoreShortfall(rules.alignment, rules.fit, below_alignment, below_fit, below_both,
                                       policy.secondary_alignment, one_below_fit, closed, unverified, not_listed)
    return available, qualified, shortfall, release


def _work_floor(row, policy, rules):
    return policy.alignment_floor(row["location"], row["raw_text"], row["salary_bands"], rules.alignment)


def _ready(row, now):
    if company_sites.current(row, now):
        return row["site_status"] != "unknown" or availability.current_check(row, now)
    return availability.current_check(row, now) and recruiter_evidence(row["company"], row["raw_text"]) is not None


def _fallback(row, now):
    if company_sites.current(row, now):
        return row["site_status"] == "unknown"
    # At the cap an unchecked board link can compete for a fallback seat.
    return company_sites.limited() and recruiter_evidence(row["company"], row["raw_text"]) is None


def _link_ok(row, policy, now, *, stretch=False):
    if company_sites.current(row, now) and row["site_status"] != "unknown":
        return row["site_status"] == "confirmed"
    return row["availability_status"] == "active" or availability.unconfirmed_pick(row, policy, now, stretch=stretch)


def _reserved_eligible(row, policy, rules, now, *, pending=True):
    # Only an undelivered reservation needs a current check. Leave it in
    # the pool while verify_finalists refreshes missing or expired evidence.
    if row["delivered_at"]:
        policy = replace(policy, excluded=exclusions.EMPTY, title_exclusions=TitleExclusions())
    elif _ready(row, now):
        if not _link_ok(row, policy, now):
            return False
    elif not pending or company_sites.expired() and not availability.current_check(row, now):
        return False
    scored_at = datetime.fromisoformat(row["scored_at"])
    if scored_at.tzinfo is None:  # SQLite's CURRENT_TIMESTAMP is UTC.
        scored_at = scored_at.replace(tzinfo=UTC)
    return (not row["acted"] and (row["delivered_at"] or not policy.posting_check(_blocked, row["raw_text"], row["assessment"]))
            and row["work_alignment"] is not None and row["fit"] >= rules.fit
            and row["work_alignment"] >= _work_floor(row, policy, rules)
            and row["latest_track"] in {t.name for t in policy.tracks}
            and scored_at >= now - timedelta(days=rules.keep_days)
            and _passes_filters(row, policy, now - timedelta(days=policy.max_age_days)))


@serialized_stage
@company_sites.verification_pass()
def verify_finalists(db_path, policy, rules, now, target_names=frozenset(), *, pick_date=None, fresh_only=False):
    policy = policy.for_database(db_path)
    day = pick_date or policy.pick_date(now)
    with connect_db(db_path) as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute(_SAVED_PICKS, (day, SCORE_REVISION, False)).fetchall():
            if row["delivered_at"] is None and _reserved_eligible(row, policy, rules, now):
                if not _ready(row, now):
                    company_sites.check(conn, row, now, policy.pick_date(now))
        checked = set()
        while True:
            ranks, candidates, _, _ = selection_pool(conn, policy, rules, now, pick_date=day)
            finalists = sorted(candidates, key=lambda item: _rank_key(item, target_names, now, policy.timezone))
            if fresh_only:
                finalists = [r for r in finalists if seat_tier(r, now, policy.timezone) <= 0]
            # Unchecked rows compete at their best possible rank. A fallback
            # drops behind every unchecked candidate on the next pass.
            pending = [row for row in finalists[:len(ranks)] if (row["id"], row["url"]) not in checked
                       and not _ready(row, now)]
            if not pending:
                break
            for row in pending:
                checked.add((row["id"], row["url"]))
                company_sites.check(conn, row, now, policy.pick_date(now))
            # Re-read after probes. A redirect can identify a past application.


def _passes_filters(row: sqlite3.Row, policy: FilterPolicy, cutoff: datetime) -> bool:
    posting = Job(**{f.name: row[f.name] for f in fields(Job)})
    stored = StoredJob(row["id"], posting, row["first_seen_at"], False)
    return evaluate_job(stored, policy, cutoff=cutoff, scored_years=row["years_required"]).eligible


@serialized_stage
@company_sites.verification_pass()
def select_daily(
    db_path: Path,
    config_path: Path,
    target_companies: set[str],
    *,
    now: datetime | None = None,
    live_at: datetime | None = None,
) -> DailySelection:
    policy = load_filter_policy(config_path, db_path)
    rules = selection_rules(config_path)
    reviewer = ReviewSettings.load(config_path)
    current = now if now is not None else datetime.now(UTC)
    pick_date = policy.pick_date(current)
    current = live_at or current
    import_cached(db_path, config_path, current)
    target_names = {words(company) for company in target_companies}
    def verify():
        verify_finalists(db_path, policy, rules, current, target_names, pick_date=pick_date)
    verify()
    with connect_db(db_path) as connection:
        connection.row_factory = sqlite3.Row
        def finalists():
            available, qualified, shortfall, release = selection_pool(connection, policy, rules, current, pick_date=pick_date)
            qualified = [row for row in qualified if _ready(row, current)]
            qualified.sort(key=lambda item: _rank_key(item, target_names, current, policy.timezone))
            return available, qualified[:len(available)], shortfall, release

        connection.execute("BEGIN IMMEDIATE")
        check_schema(connection)
        available, rows, shortfall, release = finalists()
        for backend in reviewer.providers:
            if sum("rank" not in row.keys() for row in rows) < 2:
                break
            request = review_input(rows, policy, target_names, backend)
            call_day = policy.pick_date(datetime.now(UTC))
            review_id, outcome, order = reserve_review(connection, backend, reviewer.daily_limit, request, pick_date, call_day)
            if outcome == "pending":
                connection.commit()  # Let feedback, fetch, and triage write during inference.
                outcome, order, latency, flagged = run_review(backend, request)
                verify()
                connection.execute("BEGIN IMMEDIATE")
                available, rows, shortfall, release = finalists()
                if review_input(rows, policy, target_names, backend) != request:
                    outcome = "finalists changed during review"
                    flagged = ()
                connection.execute("""
                    UPDATE shortlist_reviews SET outcome=?, ranked_ids=?, latency_ms=?, verify_ids=? WHERE id=?
                """, (outcome, json.dumps(order) if outcome == "ranked" else None, latency, json.dumps(flagged), review_id))
                trace_review(db_path, backend, request, outcome, order, latency, flagged)
            if outcome == "ranked":
                # Only break ties in tier and match probability.
                rows.sort(key=lambda row: (_rank_key(row, target_names, current, policy.timezone)[:3], order.index(row["id"])))
                break
            if outcome in ("daily call limit reached", "finalists changed during review"):
                break

        connection.executemany("DELETE FROM picks WHERE job_id = ? AND delivered_at IS NULL", ((i,) for i in release))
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
        if rows and policy.unconfirmed:
            # A confirmed pick can become blocked too. Keep each new seat's time
            # with the nightly tier checkpoint, without moving it on retries.
            stamps = {row["id"]: row["reserved_at"] or current.isoformat() for row in rows}
            connection.execute("""INSERT INTO runs(kind,run_date,status,counts)
                VALUES('inference',?,'succeeded',?) ON CONFLICT(kind,run_date)
                DO UPDATE SET counts=json_patch(counts,excluded.counts)""",
                (pick_date, json.dumps(dict(reserved_at=stamps))))

        picks = tuple(_as_pick(row, policy, rules, current) for row in connection.execute(_SAVED_PICKS, (pick_date, SCORE_REVISION, False))
                      if _reserved_eligible(row, policy, rules, current, pending=False))
        return DailySelection(pick_date, picks, shortfall, ranking_note(connection, pick_date))


def preview_verified(db_path: Path, config_path: Path, *, blocked_links=None):
    """Preview eligible checked openings without reserving a rank or making any calls."""
    now = datetime.now(UTC)
    policy, rules = load_filter_policy(config_path, db_path), selection_rules(config_path)
    with connect_db(db_path, read_only=True) as conn:
        ranks, rows, _, _ = selection_pool(conn, policy, rules, now, blocked_links=blocked_links)
        checked = [row for row in rows if _ready(row, now)]
        return sorted(checked, key=lambda r: _rank_key(r, set(), now, policy.timezone))[:len(ranks)]


def verified_near_misses(db_path, config_path, *, now=None, blocked_links=None):
    """Preview the same verified stretches without recording delivery or reserving slots."""
    policy, rules = load_filter_policy(config_path, db_path), selection_rules(config_path)
    rows, _, _ = _verified_stretches(db_path, policy, rules, now or datetime.now(UTC), blocked_links)
    return rows


@serialized_stage
@company_sites.verification_pass()
def _verified_stretches(db_path, policy, rules, current, blocked_links=None):
    """Verify one additional stretch independently of the number of open seats."""
    day = policy.pick_date(current)
    checked = set()
    with connect_db(db_path) as conn:
        check_schema(conn)
        while True:
            # Re-read after each probe. The URL, a score, feedback or a main
            # pick can change while waiting for the application destination.
            near, active = [], []
            _, _, shortfall, _ = selection_pool(conn, policy, rules, current, stretches=near)
            shown, = conn.execute("SELECT count(*) FROM stretch_picks WHERE pick_date=? AND delivered_at IS NOT NULL", (day,)).fetchone()
            if shown >= rules.stretch.limit:
                return [], shown, shortfall
            for row in sorted(near, key=lambda row: _rank_key(row, set(), current, policy.timezone)):
                key = row["id"], row["url"]
                if _ready(row, current):
                    active.append(row)
                    if len(active) + shown == rules.stretch.limit:
                        return active, shown, shortfall
                elif key not in checked:
                    checked.add(key)
                    company_sites.check(conn, row, current, day)
                    if blocked_links is not None:
                        status = conn.execute("""SELECT coalesce(nullif(c.status,'unknown'),a.status)
                            FROM job_availability a LEFT JOIN company_checks c USING(job_id,url)
                            WHERE a.job_id=?""", (row["id"],)).fetchone()
                        if status and status[0] not in ("active", "confirmed"):
                            blocked_links.append((row["id"], status[0]))
                    break
            else:
                return active, shown, shortfall


def read_daily_picks(
    db_path: Path,
    config_path: Path,
    *,
    now: datetime | None = None,
    live_at: datetime | None = None,
) -> tuple[DailySelection, dict[int, str]]:
    policy = load_filter_policy(config_path, db_path)
    current = now if now is not None else datetime.now(UTC)
    pick_date = policy.pick_date(current)
    current = live_at or current
    rules = selection_rules(config_path)
    with connect_db(db_path, read_only=True) as connection:
        check_schema(connection)
        connection.row_factory = sqlite3.Row
        rows = connection.execute(_SAVED_PICKS, (pick_date, SCORE_REVISION, True)).fetchall()
        picks = tuple(_as_pick(row, policy, rules, current) for row in rows
                      if _reserved_eligible(row, policy, rules, current, pending=False))
        delivered = {row["id"]: row["delivered_at"] for row in rows if row["delivered_at"] is not None}
        return DailySelection(pick_date, picks, ranking=ranking_note(connection, pick_date)), delivered


@company_sites.verification_pass()
def delivery_picks(db_path, config_path, *, now=None, live_at=None, target_companies=frozenset()):
    live_at = live_at or datetime.now(UTC)
    selected = select_daily(db_path, config_path, target_companies, now=now or live_at, live_at=live_at)
    saved, receipts = read_daily_picks(db_path, config_path, now=now or live_at, live_at=live_at)
    saved = replace(saved, shortfall=selected.shortfall)
    policy, rules = load_filter_policy(config_path, db_path), selection_rules(config_path)
    if not rules.stretch.limit or saved.date != policy.pick_date(live_at):
        return saved, receipts
    rows, shown, shortfall = _verified_stretches(db_path, policy, rules, live_at)
    if not rows:
        return replace(saved, shortfall=shortfall or saved.shortfall), receipts
    def reason(row):
        gap = gap_description(row) if policy.notes == "model" else None
        return gap or "Fit is one point below the cutoff."

    stretches = tuple(
        _as_pick({**row, "rank": rank, "review_flag": False, "reason": reason(row), "evidence": "[]"},
                 policy, rules, live_at, stretch=True)
        for rank, row in enumerate(rows, shown + 1)
    )
    # Report only the jobs still unshown after delivery.
    if shortfall:
        shortfall = replace(shortfall, below_fit_only=shortfall.below_fit_only - len(stretches),
                            one_below_fit=shortfall.one_below_fit - sum(p.fit == rules.fit - 1 for p in stretches))
    return replace(saved, stretches=stretches, shortfall=shortfall), receipts


def save_delivery(db_path: Path, selection: DailySelection, now: datetime) -> dict:
    """Publish picks together. Replays preserve the original delivery times."""
    stamp = now.astimezone(UTC).isoformat()
    day = selection.date
    with connect_db(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.row_factory = sqlite3.Row
        openings = Openings(db)

        def unique(pick):
            row = db.execute("SELECT title,raw_text,location FROM jobs WHERE id=?", (pick.job_id,)).fetchone()
            return row is not None and openings.add(row)

        db.executemany("""UPDATE picks SET delivered_at=?
            WHERE job_id=? AND pick_date=? AND score_revision=? AND delivered_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM latest_decisions f WHERE f.job_id=picks.job_id AND (action IN ('skip','applied') OR reopened))""",
            ((stamp, pick.job_id, day, SCORE_REVISION) for pick in selection.picks if unique(pick)))
        picks, = db.execute("SELECT count(*) FROM picks WHERE pick_date=? AND delivered_at IS NOT NULL",
                            (day,)).fetchone()
        db.executemany("""INSERT INTO stretch_picks(job_id,pick_date,rank,delivered_at)
            SELECT ?1,?2,1,?3 WHERE NOT EXISTS (SELECT 1 FROM feedback WHERE job_id=?1)
              AND NOT EXISTS (SELECT 1 FROM stretch_picks WHERE pick_date=?2 AND delivered_at IS NOT NULL)
            ON CONFLICT DO NOTHING""",
            ((pick.job_id, day, stamp) for pick in selection.stretches[:1] if unique(pick)))
        stretches, = db.execute("SELECT count(*) FROM stretch_picks WHERE pick_date=? AND delivered_at IS NOT NULL",
                                (day,)).fetchone()
    counts = {"picks": picks, "stretches": stretches}
    if not picks and not stretches and selection.shortfall:
        counts["shortfall"] = selection.shortfall.explain()
    return counts


def seat_tier(row, now, zone):
    """The returning seat counts before fresh inventory for paging and stopping."""
    return SECOND_LOOK if row["first_shown"] else row_age(row, now, zone).tier


def _rank_key(row, target_names, now, zone):
    age = row_age(row, now, zone)
    _, effort = application_effort(row["url"], row["ats"] or row["source"])
    # Keep existing reservations stable within each confirmation group.
    prior = row["rank"] if "rank" in row.keys() else 4
    return (
        (_fallback(row, now), prior),
        SECOND_LOOK if row["first_shown"] else age.tier, -json.loads(row["assessment"]).get("match", 0), -age.stamp,
        -(row["work_alignment"] + row["fit"]), -row["fit"], _EFFORT_ORDER[effort],
        words(row["company"]) not in target_names, row["id"],
    )


def _as_pick(row, policy, rules, now, *, stretch=False) -> Pick:
    age = row_age(row, now, policy.timezone)
    ats, effort = application_effort(row["url"], row["ats"] or row["source"])
    pay_label = policy.salary(row["salary_bands"], row["raw_text"], row["location"])[1] if policy.minimum_annual_base_usd else None
    location = row["location"]
    mode = row["work_mode"]
    if policy.scope == "us":
        workplace = resolve_us(location, row["raw_text"], mode)
        location = workplace.label
        mode = workplace.mode
    elif policy.location_status(location, row["raw_text"]) == "us_remote":
        mode = "remote"
    elif mode == "remote" or (mode == "onsite" and "remote" in words(location or "").split()):
        mode = None
    market = None
    if policy.secondary_alignment:
        floor = _work_floor(row, policy, rules)
        tier = "Secondary market" if floor > rules.alignment else "Core market or US remote"
        market = f"{tier} · work ≥{floor}/10"
    reason = row["reason"]
    assessment = json.loads(row["assessment"])
    if (not stretch and reason == (assessment.get("credential_block") or {}).get("reason")
            and not policy.posting_check(_blocked, row["raw_text"], row["assessment"])):
        reason = f"Nemotron match probability {assessment['match']:.1%}." if "match" in assessment else ""
    # This fallback means there was a single check and no specific evidence
    # pair to display. It is not confirmation of the full job requirements.
    if reason.endswith("The qualification check passed."):
        reason = reason.removesuffix("The qualification check passed.") + (
            "Only one criterion was checked. Verify the full requirements in the posting."
        )
    return Pick(
        row["id"], row["rank"], display_label(row["company"]), display_label(row["title"]), row["company_url"] or row["url"], location, mode,
        row["track"], row["fit"], row["work_alignment"], ats, effort, reason, tuple(json.loads(row["evidence"])), row["source"], pay_label, market,
        bool(row["review_flag"]), age.label, not stretch and (row["site_status"] == "confirmed" or row["availability_status"] == "active"),
    )
