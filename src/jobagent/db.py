from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, fields, replace
from datetime import date, datetime, timedelta
from functools import wraps
import json
from pathlib import Path
import sqlite3

from jobagent import applications, outreach
from jobagent.release import RELEASED, untracked_application
from jobagent.pipeline.identity import posting_aliases, url_aliases
from jobagent.pipeline.locations import location_identity
from jobagent.pipeline.normalize import Job, display_label


SCHEMA_VERSION = 31
SCORE_REVISION = 6
# Only today's undelivered reservations made with an older scorer can re-enter the shortlist.
PICK_BLOCKS_RESELECTION = "(picks.delivered_at IS NOT NULL OR picks.pick_date IS NOT :pick_date OR picks.score_revision >= :revision)"

_SCORES_SCHEMA = """
    CREATE TABLE job_scores (
        job_id INTEGER NOT NULL REFERENCES jobs(id),
        model TEXT NOT NULL,
        track TEXT NOT NULL CHECK (track IN ('da', 'ds', 'mle', 'biz', 'other')),
        fit INTEGER NOT NULL CHECK (fit BETWEEN 1 AND 10),
        work_alignment INTEGER CHECK (work_alignment BETWEEN 1 AND 10),
        score_revision INTEGER NOT NULL DEFAULT 0 CHECK (score_revision >= 0),
        years_required REAL CHECK (years_required >= 0),
        work_mode TEXT CHECK (work_mode IN ('remote', 'hybrid', 'onsite')),
        reason TEXT NOT NULL,
        evidence TEXT NOT NULL CHECK (json_valid(evidence) AND json_type(evidence) = 'array'),
        flags TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(flags) AND json_type(flags) = 'array'),
        assessment TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(assessment)),
        scored_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        PRIMARY KEY (job_id, model, score_revision)
    ) STRICT
    """
_PICKS_SCHEMA = """
    CREATE TABLE picks (
        job_id INTEGER NOT NULL UNIQUE REFERENCES jobs(id),
        pick_date TEXT NOT NULL,
        track TEXT NOT NULL CHECK (track IN ('da', 'ds', 'mle', 'biz')),
        rank INTEGER NOT NULL CHECK (rank BETWEEN 1 AND 3),
        discord_message_id TEXT UNIQUE,
        score_revision INTEGER NOT NULL DEFAULT 0 CHECK (score_revision >= 0),
        delivered_at TEXT,
        PRIMARY KEY (pick_date, rank, score_revision)
    ) STRICT
    """

_SCHEMA = (
    """
    CREATE TABLE jobs (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL,
        company TEXT NOT NULL,
        title TEXT NOT NULL,
        location TEXT,
        url TEXT NOT NULL UNIQUE,
        ats TEXT,
        posted_at TEXT,
        first_seen_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        raw_text TEXT NOT NULL,
        dedupe_key TEXT NOT NULL UNIQUE
    ) STRICT
    """,
    _SCORES_SCHEMA,
    _PICKS_SCHEMA,
    """
    CREATE TABLE feedback (
        id INTEGER PRIMARY KEY,
        job_id INTEGER NOT NULL REFERENCES jobs(id),
        action TEXT NOT NULL CHECK (action IN ('applied', 'skip', 'later')),
        reason TEXT,
        note TEXT,
        discord_interaction_id TEXT UNIQUE,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    ) STRICT
    """,
    """
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        run_date TEXT NOT NULL,
        started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        finished_at TEXT,
        status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'partial', 'failed')),
        counts TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(counts) AND json_type(counts) = 'object'),
        error TEXT,
        UNIQUE (kind, run_date)
    ) STRICT
    """,
)

_TABLES = ("jobs", "job_scores", "picks", "feedback", "runs")

_REVIEW_SCHEMA = """
    CREATE TABLE IF NOT EXISTS shortlist_reviews (
        id INTEGER PRIMARY KEY, pick_date TEXT NOT NULL, score_revision INTEGER NOT NULL,
        provider TEXT NOT NULL, prompt_hash TEXT NOT NULL, candidate_ids TEXT NOT NULL,
        call_day TEXT, outcome TEXT NOT NULL, ranked_ids TEXT, latency_ms INTEGER,
        verify_ids TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(verify_ids)),
        UNIQUE(pick_date, score_revision, provider, prompt_hash)
    ) STRICT
"""

_DISCOVERY_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS job_aliases (
        alias TEXT PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id)
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS employer_board_plan (
        run_date TEXT NOT NULL, board_key TEXT NOT NULL, PRIMARY KEY(run_date, board_key)
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS hiringcafe_jobs (
        external_id TEXT PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id)
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS hiringcafe_runs (
        run_date TEXT PRIMARY KEY, requests INTEGER NOT NULL DEFAULT 0, details INTEGER NOT NULL DEFAULT 0,
        retry_after REAL NOT NULL DEFAULT 0, searches TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(searches))
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS hiringcafe_unavailable (
        run_date TEXT NOT NULL REFERENCES hiringcafe_runs(run_date), external_id TEXT NOT NULL,
        PRIMARY KEY (run_date, external_id)
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS hiringcafe_queue (
        external_id TEXT PRIMARY KEY, posted_on TEXT, first_seen_on TEXT NOT NULL, preview TEXT
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS hiringcafe_seen (
        external_id TEXT PRIMARY KEY, first_seen_on TEXT NOT NULL
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS himalayas_listings (
        guid TEXT PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id)
    ) STRICT""",
    "CREATE INDEX IF NOT EXISTS himalayas_by_job ON himalayas_listings(job_id)",
    """CREATE TABLE IF NOT EXISTS himalayas_hits (
        phrase TEXT NOT NULL, guid TEXT NOT NULL REFERENCES himalayas_listings(guid),
        PRIMARY KEY (phrase,guid)
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS himalayas_pages (
        run_date TEXT NOT NULL, phrase TEXT NOT NULL, page INTEGER NOT NULL,
        returned INTEGER NOT NULL, new_ids INTEGER NOT NULL, estimated_total INTEGER, inserted INTEGER NOT NULL,
        PRIMARY KEY(run_date,phrase,page)
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS himalayas_usage (
        request_day TEXT PRIMARY KEY, requests INTEGER NOT NULL DEFAULT 0, retry_after REAL NOT NULL DEFAULT 0
    ) STRICT""",
    "CREATE INDEX IF NOT EXISTS jobs_company_title ON jobs(company COLLATE NOCASE, title COLLATE NOCASE)",
)


class DatabaseSchemaError(RuntimeError):
    """The database schema is incompatible with this version of the agent."""


@dataclass(frozen=True)
class StoredJob:
    id: int
    posting: Job
    first_seen_at: str
    already_seen: bool


@contextmanager
def connect_db(path: Path, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
    target = f"{path.resolve().as_uri()}?mode=ro" if read_only else str(path)
    with closing(sqlite3.connect(target, uri=read_only)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.create_function("display_label", 1, display_label, deterministic=True)
        yield connection


@contextmanager
def stage_lock(db_path: Path, stage: str, *, blocking=True):
    import fcntl
    with db_path.with_suffix(f".{stage}.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


def serialized_stage(function):
    """A manual command and the WSL service can share a DB without duplicating network or model work."""
    @wraps(function)
    def run(db_path, *args, **kwargs):
        with stage_lock(db_path, function.__name__):
            return function(db_path, *args, **kwargs)
    return run


def _upgrade_delivery(connection):
    if not any(r[1] == "delivered_at" for r in connection.execute("PRAGMA table_info(picks)")):
        connection.execute("ALTER TABLE picks ADD COLUMN delivered_at TEXT")
    columns = {r[1] for r in connection.execute("PRAGMA table_info(stretch_picks)")}
    rebuild = bool(columns) and "delivered_at" not in columns
    if rebuild:
        connection.execute("ALTER TABLE stretch_picks RENAME TO old_stretch_picks")
    connection.execute("""CREATE TABLE IF NOT EXISTS stretch_picks (
        job_id INTEGER PRIMARY KEY REFERENCES jobs(id), pick_date TEXT NOT NULL,
        rank INTEGER NOT NULL CHECK (rank BETWEEN 1 AND 3),
        discord_message_id TEXT UNIQUE, delivered_at TEXT, UNIQUE(pick_date, rank)
    ) STRICT""")
    if rebuild:
        connection.execute("""INSERT INTO stretch_picks(job_id,pick_date,rank,discord_message_id)
            SELECT job_id,pick_date,rank,discord_message_id FROM old_stretch_picks""")
        connection.execute("DROP TABLE old_stretch_picks")
    # The old receipts establish a local calendar day, never an exact time.
    for table in ("picks", "stretch_picks"):
        connection.execute(f"""UPDATE {table} SET delivered_at=pick_date
                               WHERE discord_message_id IS NOT NULL AND delivered_at IS NULL""")


def _upgrade_posters(connection):
    if not any(r[1] == "poster" for r in connection.execute("PRAGMA table_info(job_availability)")):
        connection.execute("ALTER TABLE job_availability ADD COLUMN poster TEXT CHECK(poster IS NULL OR json_valid(poster))")
    _upgrade_company_sites(connection)


def _upgrade_company_sites(connection):
    connection.execute("CREATE INDEX IF NOT EXISTS jobs_employer ON jobs(company COLLATE NOCASE)")
    connection.execute("CREATE INDEX IF NOT EXISTS aliases_by_job ON job_aliases(job_id)")
    connection.execute("""CREATE TABLE IF NOT EXISTS company_checks (
        job_id INTEGER PRIMARY KEY REFERENCES jobs(id), url TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('confirmed','not_listed','unknown')),
        posting TEXT, checked_at REAL NOT NULL, expires REAL NOT NULL, day TEXT NOT NULL
    ) STRICT""")
    connection.execute("""CREATE TABLE IF NOT EXISTS company_sites (
        employer TEXT PRIMARY KEY, sites TEXT NOT NULL CHECK(json_valid(sites)), expires REAL NOT NULL
    ) STRICT""")
    connection.execute("""CREATE TABLE IF NOT EXISTS company_usage (
        day TEXT NOT NULL, employer TEXT NOT NULL, requests INTEGER NOT NULL,
        PRIMARY KEY(day, employer)
    ) STRICT""")
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _finish_upgrade(connection):
    version = _schema_version(connection)
    _upgrade_delivery(connection)
    if version < 26:
        outreach.upgrade(connection)
    from jobagent import contact_cards
    contact_cards.upgrade(connection)
    connection.execute("""CREATE TABLE IF NOT EXISTS today_decisions (
        receipt TEXT PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id),
        action TEXT NOT NULL, feedback_id INTEGER, stage_id INTEGER, contact_id INTEGER,
        undone INTEGER NOT NULL DEFAULT 0
    ) STRICT""")
    from jobagent import followups
    followups.upgrade(connection)
    _upgrade_posters(connection)


def initialize_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect_db(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        version = _schema_version(connection)
        if version == SCHEMA_VERSION:
            return
        if version == 30:
            _upgrade_company_sites(connection)
            return
        if version == 29:
            _upgrade_posters(connection)
            return
        if version == 20:
            # v20 limited each day to slots 1–5. Change only that constraint
            # inside this transaction, retaining all ratings and Discord IDs.
            connection.execute("ALTER TABLE blind_reviews RENAME TO blind_reviews_v20")
        # Freeze exactly what was shown, independently of re-ingestion, rescores and applications.
        connection.execute("""CREATE TABLE IF NOT EXISTS blind_reviews (
            job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
            day TEXT NOT NULL, slot INTEGER NOT NULL CHECK(slot >= 1),
            role_key TEXT NOT NULL UNIQUE, content_hash TEXT NOT NULL UNIQUE,
            snapshot TEXT NOT NULL CHECK(json_valid(snapshot)),
            split TEXT NOT NULL CHECK(split IN ('train','holdout')),
            agent_work INTEGER, agent_fit INTEGER, agent_track TEXT, score_revision INTEGER, criteria_version INTEGER,
            discord_message_id TEXT UNIQUE,
            work INTEGER CHECK(work BETWEEN 1 AND 10), fit INTEGER CHECK(fit BETWEEN 1 AND 10),
            note TEXT, rated_at TEXT, independent INTEGER CHECK(independent IN (0,1)),
            passed INTEGER NOT NULL DEFAULT 0 CHECK(passed IN (0,1)),
            UNIQUE(day,slot),
            CHECK((work IS NULL AND fit IS NULL AND independent IS NULL)
                OR (work IS NOT NULL AND fit IS NOT NULL AND independent IS NOT NULL AND passed=0))
        ) STRICT""")
        if version == 20:
            connection.execute("INSERT INTO blind_reviews SELECT * FROM blind_reviews_v20")
            connection.execute("DROP TABLE blind_reviews_v20")
        if version in (22, 23):
            connection.execute("ALTER TABLE review_checks RENAME TO old_review_checks")
        connection.execute("""CREATE TABLE IF NOT EXISTS review_checks (
            job_id INTEGER NOT NULL REFERENCES jobs(id), position INTEGER NOT NULL,
            requirement TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('required','preferred')),
            answer TEXT CHECK(answer IN ('supported','partial','missing','skip')),
            fact_hash TEXT, revision INTEGER NOT NULL DEFAULT 0, answered_at TEXT,
            PRIMARY KEY(job_id,position), UNIQUE(job_id,requirement),
            CHECK(fact_hash IS NULL OR answer IN ('supported','partial'))
        ) STRICT""")
        connection.execute("""CREATE TABLE IF NOT EXISTS review_extensions (
            day TEXT PRIMARY KEY
        ) STRICT""")
        # Preserve rejected questions, including any existing judgments, outside the active queue.
        connection.execute("""CREATE TABLE IF NOT EXISTS retired_review_checks (
            job_id INTEGER NOT NULL REFERENCES jobs(id), position INTEGER NOT NULL,
            requirement TEXT NOT NULL, kind TEXT NOT NULL, answer TEXT, fact_hash TEXT,
            revision INTEGER NOT NULL, answered_at TEXT,
            reason TEXT NOT NULL CHECK(reason IN ('upgrade','owner')),
            PRIMARY KEY(job_id,requirement)
        ) STRICT""")
        if version in (22, 23):
            from jobagent.pipeline.annotations import repair_checks
            repair_checks(connection, version)
            connection.execute("DROP TABLE old_review_checks")
        if 19 <= version <= 28:
            _finish_upgrade(connection)
            return
        connection.execute("""CREATE TABLE IF NOT EXISTS contact_usage (
            day TEXT NOT NULL, operation TEXT NOT NULL, calls INTEGER NOT NULL CHECK (calls >= 0),
            PRIMARY KEY(day, operation)
        ) STRICT""")
        connection.execute("""CREATE TABLE IF NOT EXISTS contact_cache (
            job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
            checked_at INTEGER NOT NULL, retry_after INTEGER NOT NULL, result TEXT NOT NULL CHECK(json_valid(result)),
            profile TEXT, contacted_at INTEGER
        ) STRICT""")
        connection.execute("CREATE INDEX IF NOT EXISTS contact_profile ON contact_cache(profile)")
        if version == 18:
            _finish_upgrade(connection)
            return
        connection.execute(_REVIEW_SCHEMA)
        if not any(r[1] == "verify_ids" for r in connection.execute("PRAGMA table_info(shortlist_reviews)")):
            connection.execute("ALTER TABLE shortlist_reviews ADD COLUMN verify_ids TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(verify_ids))")
        connection.execute("CREATE INDEX IF NOT EXISTS shortlist_call_day ON shortlist_reviews(call_day)")
        connection.execute("""CREATE TABLE IF NOT EXISTS job_availability (
            job_id INTEGER PRIMARY KEY REFERENCES jobs(id), url TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('active','closed','unverified')),
            reason TEXT NOT NULL, destination TEXT NOT NULL, checked_at REAL NOT NULL, retry_after REAL NOT NULL
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS source_import_state (
            source TEXT NOT NULL, external_id TEXT NOT NULL, observed TEXT NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY(source, external_id))""")
        connection.execute("""CREATE TABLE IF NOT EXISTS triage_checkpoints (
            job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            phase TEXT NOT NULL CHECK (phase IN ('work','fit')),
            fingerprint TEXT NOT NULL, result TEXT NOT NULL CHECK(json_valid(result)),
            PRIMARY KEY (job_id, phase)
        ) STRICT""")
        if 5 <= version <= 13 and not any(r[1] == "assessment" for r in connection.execute("PRAGMA table_info(job_scores)")):
            connection.execute("ALTER TABLE job_scores ADD COLUMN assessment TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(assessment))")
        queue_columns = {col[1] for col in connection.execute("PRAGMA table_info(hiringcafe_queue)")}
        if queue_columns and "preview" not in queue_columns:
            connection.execute("ALTER TABLE hiringcafe_queue ADD COLUMN preview TEXT")
        connection.execute("""CREATE TABLE IF NOT EXISTS nextplay_usage (
            day TEXT PRIMARY KEY, requests INTEGER NOT NULL DEFAULT 0, searches INTEGER NOT NULL DEFAULT 0,
            details INTEGER NOT NULL DEFAULT 0, retry_after REAL NOT NULL DEFAULT 0
        ) STRICT""")
        connection.execute("""CREATE TABLE IF NOT EXISTS nextplay_pages (
            day TEXT NOT NULL, phrase TEXT NOT NULL, start INTEGER NOT NULL, next_offset INTEGER,
            hits INTEGER NOT NULL, ids TEXT NOT NULL CHECK(json_valid(ids)), PRIMARY KEY(day,phrase,start)
        ) STRICT""")
        connection.execute("""CREATE TABLE IF NOT EXISTS nextplay_listings (
            external_id TEXT PRIMARY KEY, first_seen TEXT NOT NULL, posted TEXT, preview TEXT,
            tried TEXT, job_id INTEGER REFERENCES jobs(id), closed INTEGER NOT NULL DEFAULT 0
        ) STRICT""")
        if 11 <= version <= 17:
            applications.upgrade(connection)
            _finish_upgrade(connection)
            return
        if version == 0:
            for statement in _SCHEMA:
                connection.execute(statement)
        elif 1 <= version < 5:
            _upgrade_ranked_picks(connection, version)
        elif version == 6:
            connection.execute("ALTER TABLE hiringcafe_runs ADD COLUMN details INTEGER NOT NULL DEFAULT 0")
            # Older runs counted only total HTTP requests. Allow for the handshake and each successful search.
            connection.execute("""UPDATE hiringcafe_runs SET details=MAX(0, requests - 2 -
                                  (SELECT COUNT(*) FROM json_each(hiringcafe_runs.searches)))""")
        elif version not in (5, 7, 8, 9, 10):
            raise DatabaseSchemaError(f"Expected database schema {SCHEMA_VERSION}, found {version}.")
        for statement in _DISCOVERY_SCHEMA:
            connection.execute(statement)
        applications.upgrade(connection)
        if version:
            connection.execute("""INSERT OR IGNORE INTO employer_board_plan(run_date,board_key)
                SELECT r.run_date, s.key FROM runs r, json_each(r.counts, '$.sources') s
                WHERE r.kind='fetch' AND (s.key LIKE 'greenhouse/%' OR s.key LIKE 'ashby/%' OR s.key LIKE 'lever/%')""")
        job_columns = {row[1] for row in connection.execute("PRAGMA table_info(jobs)")}
        if "salary_bands" not in job_columns:
            connection.execute("ALTER TABLE jobs ADD COLUMN salary_bands TEXT CHECK (salary_bands IS NULL OR json_valid(salary_bands))")
        if "expires_at" not in job_columns:
            connection.execute("ALTER TABLE jobs ADD COLUMN expires_at INTEGER")
        if version == 6:
            # Recover IDs from old successful searches whose detail download never completed.
            connection.execute("""
                INSERT OR IGNORE INTO hiringcafe_queue(external_id,first_seen_on)
                SELECT ids.value, MIN(r.run_date)
                FROM hiringcafe_runs r, json_each(r.searches) searches, json_each(searches.value) ids
                WHERE NOT EXISTS (SELECT 1 FROM hiringcafe_jobs WHERE external_id=ids.value)
                  AND NOT EXISTS (SELECT 1 FROM hiringcafe_unavailable WHERE external_id=ids.value AND run_date=r.run_date)
                GROUP BY ids.value
            """)
        if version in (6, 7):
            connection.execute("""
                INSERT OR IGNORE INTO hiringcafe_seen(external_id,first_seen_on)
                SELECT id, MIN(day) FROM (
                    SELECT ids.value AS id, r.run_date AS day FROM hiringcafe_runs r,
                        json_each(r.searches) searches, json_each(searches.value) ids
                    UNION ALL SELECT external_id,first_seen_on FROM hiringcafe_queue
                    UNION ALL SELECT external_id,run_date FROM hiringcafe_unavailable
                ) GROUP BY id
            """)
            connection.execute("""INSERT OR IGNORE INTO hiringcafe_seen(external_id,first_seen_on)
                SELECT h.external_id,substr(j.first_seen_at,1,10) FROM hiringcafe_jobs h JOIN jobs j ON j.id=h.job_id""")
        if version:
            # Prefer a previously shown opening if old sources stored an exact alias twice.
            for job_id, url, company in connection.execute("""
                    SELECT j.id,j.url,j.company FROM jobs j ORDER BY
                    EXISTS(SELECT 1 FROM picks WHERE job_id=j.id) DESC,
                    EXISTS(SELECT 1 FROM feedback WHERE job_id=j.id) DESC, j.id"""):
                _remember_aliases(connection, job_id, url_aliases(url, company))
        _finish_upgrade(connection)


def upgrade_db_if_needed(path: Path) -> None:
    with connect_db(path, read_only=True) as connection:
        version = _schema_version(connection)
    if 1 <= version < SCHEMA_VERSION:
        initialize_db(path)


def _upgrade_ranked_picks(connection: sqlite3.Connection, version: int) -> None:
    columns = "job_id, model, track, fit, years_required, work_mode, reason, evidence, flags, scored_at"
    if version >= 2:
        columns += ", work_alignment"
    if version >= 3:
        columns += ", score_revision"
    connection.execute("ALTER TABLE job_scores RENAME TO old_scores")
    connection.execute(_SCORES_SCHEMA)
    connection.execute(f"INSERT INTO job_scores ({columns}) SELECT {columns} FROM old_scores ORDER BY rowid")
    connection.execute("DROP TABLE old_scores")
    if version == 4:
        # Picks already carry the revision that selected them, including superseded same-day ranks.
        return
    rank = "ROW_NUMBER() OVER (PARTITION BY pick_date ORDER BY rank, job_id)" if version == 1 else "rank"
    connection.execute("ALTER TABLE picks RENAME TO old_picks")
    connection.execute(_PICKS_SCHEMA)
    connection.execute(f"""
        INSERT INTO picks (job_id, pick_date, track, rank, discord_message_id, score_revision)
        SELECT job_id, pick_date, track, {rank}, discord_message_id, COALESCE((
            SELECT score_revision FROM job_scores
            WHERE job_id = old_picks.job_id AND track = old_picks.track
            ORDER BY julianday(scored_at) DESC, rowid DESC LIMIT 1
        ), 0)
        FROM old_picks
    """)
    connection.execute("DROP TABLE old_picks")


def database_counts(path: Path) -> dict[str, int]:
    with connect_db(path, read_only=True) as connection:
        connection.execute("BEGIN")
        check_schema(connection)
        return {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in _TABLES
        }


def save_jobs(path: Path, jobs: list[Job]) -> int:
    if not jobs:
        return 0
    with connect_db(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        return sum(store_job(connection, job)[1] for job in jobs)


def _remember_aliases(connection, job_id, keys, url=None):
    connection.executemany("INSERT OR IGNORE INTO job_aliases(alias,job_id) VALUES (?,?)",
                           ((key, job_id) for key in keys))
    for key in keys:
        if key.startswith("url:"):
            applications.index_link(connection, job_id, "https://" + key[4:])
    if url and "#" in url:
        # A single-page board can put the job ID in a fragment route.
        applications.index_link(connection, job_id, url)


def store_job(connection: sqlite3.Connection, job: Job, *, external_id: str | None = None,
              aliases=(), first_seen: str | None = None) -> tuple[int, bool]:
    keys = posting_aliases(job, aliases)
    if external_id:
        keys.add(f"provider:{job.source}:{external_id}")
    row = connection.execute("""
        SELECT job_id FROM job_aliases WHERE alias IN (SELECT value FROM json_each(?))
        ORDER BY job_id LIMIT 1""", (json.dumps(sorted(keys)),)).fetchone()
    weak_key = row is None
    if row is None:
        row = connection.execute(
            "SELECT id FROM jobs WHERE url=? OR dedupe_key=? ORDER BY (url=?) DESC, id LIMIT 1",
            (job.url, job.dedupe_key, job.url),
        ).fetchone()
    if row is None and job.location:
        candidates = connection.execute("""
            SELECT id, location FROM jobs WHERE
            (company=?1 COLLATE NOCASE OR (company LIKE '%&%;%' AND display_label(company)=?1 COLLATE NOCASE))
            AND (title=?2 COLLATE NOCASE OR (title LIKE '%&%;%' AND display_label(title)=?2 COLLATE NOCASE))
            AND source != ? AND (source IN ('hiringcafe','himalayas','freehire','headcount','nextplay') OR ? IN ('hiringcafe','himalayas','freehire','headcount','nextplay'))
            AND (? != 'himalayas' OR NOT EXISTS (SELECT 1 FROM himalayas_listings h WHERE h.job_id=jobs.id))
        """, (job.company, job.title, job.source, job.source, job.source)).fetchall()
        if candidates:
            locations = location_identity(job.location)
            matches = [i for i, label in candidates if locations and location_identity(label) == locations]
            if len(matches) == 1:
                row = (matches[0],)
    if row and weak_key:
        from jobagent.pipeline.duplicates import separate_listing

        existing = connection.execute(
            "SELECT source,url,raw_text,posted_at,location FROM jobs WHERE id=?", (row[0],)
        ).fetchone()
        if existing[1] != job.url and separate_listing(job, existing):
            job = replace(job, dedupe_key=json.dumps([job.dedupe_key, job.url]))
            row = None
    if row:
        # Prefer the canonical posting. A second source may fill missing pay evidence.
        if job.salary_bands is not None:
            connection.execute("""UPDATE jobs SET salary_bands=? WHERE id=?
                AND ((url=? AND source=?) OR (? != '[]' AND COALESCE(salary_bands,'[]')='[]'))""",
                (job.salary_bands, row[0], job.url, job.source, job.salary_bands))
        if external_id:
            connection.execute("""UPDATE jobs SET url=? WHERE id=? AND source=? AND url!=?
                AND EXISTS(SELECT 1 FROM job_aliases WHERE alias=? AND job_id=jobs.id)
                AND NOT EXISTS(SELECT 1 FROM jobs other WHERE other.url=? AND other.id!=jobs.id)
                AND NOT EXISTS(SELECT 1 FROM stretch_picks WHERE job_id=jobs.id AND delivered_at IS NOT NULL)
                AND NOT EXISTS(SELECT 1 FROM picks WHERE job_id=jobs.id AND delivered_at IS NOT NULL)""",
                (job.url, row[0], job.source, job.url, f"provider:{job.source}:{external_id}", job.url))
        old = connection.execute("SELECT raw_text, title FROM jobs WHERE id=? AND url=? AND source=?",
                                     (row[0], job.url, job.source)).fetchone()
        if old and job.raw_text and (old[0] != job.raw_text or display_label(old[1]) != job.title):
            # Delivered receipts and their scored evidence are history. Re-score changed pending jobs.
            delivered = connection.execute("""
                SELECT 1 FROM picks WHERE job_id=?1 AND delivered_at IS NOT NULL
                UNION ALL SELECT 1 FROM stretch_picks WHERE job_id=?1 AND delivered_at IS NOT NULL""", (row[0],)).fetchone()
            if not delivered:
                connection.execute("DELETE FROM picks WHERE job_id=?", (row[0],))
                connection.execute("DELETE FROM job_scores WHERE job_id=? AND score_revision=?", (row[0], SCORE_REVISION))
                connection.execute("DELETE FROM company_checks WHERE job_id=?", (row[0],))
                connection.execute("DELETE FROM job_availability WHERE job_id=? AND url=?", (row[0], job.url))
            connection.execute("UPDATE jobs SET raw_text=?, title=? WHERE id=?", (job.raw_text, job.title, row[0]))
        if old and (job.expires_at is not None or external_id and job.source in ("freehire", "headcount")):
            connection.execute("UPDATE jobs SET expires_at=? WHERE id=?", (job.expires_at, row[0]))
        connection.execute("""UPDATE jobs SET location=?, dedupe_key=? WHERE id=? AND url=? AND source=?
                AND location IS NOT ? AND NOT EXISTS (SELECT 1 FROM jobs WHERE dedupe_key=? AND id!=?)""",
                (job.location, job.dedupe_key, row[0], job.url, job.source, job.location, job.dedupe_key, row[0]))
        connection.execute("""
            UPDATE jobs SET posted_at=COALESCE(posted_at, ?), ats=COALESCE(ats, ?)
            WHERE id=? AND (posted_at IS NULL OR ats IS NULL)
              AND (url=? OR (source!=? AND (source IN ('hiringcafe','himalayas','freehire','headcount','nextplay') OR ? IN ('hiringcafe','himalayas','freehire','headcount','nextplay'))))
        """, (job.posted_at, job.ats, row[0], job.url, job.source, job.source))
        if external_id and job.raw_text:
            connection.execute("UPDATE jobs SET raw_text=? WHERE id=? AND raw_text=''", (job.raw_text, row[0]))
        _remember_aliases(connection, row[0], keys, job.url)
        return row[0], False
    cursor = connection.execute("""
        INSERT INTO jobs (source, company, title, location, url, ats, posted_at, raw_text, dedupe_key, expires_at, salary_bands)
        VALUES (:source, :company, :title, :location, :url, :ats, :posted_at, :raw_text, :dedupe_key, :expires_at, :salary_bands)
    """, asdict(job))
    if first_seen:
        connection.execute("UPDATE jobs SET first_seen_at=? WHERE id=?", (first_seen, cursor.lastrowid))
    _remember_aliases(connection, cursor.lastrowid, keys, job.url)
    return cursor.lastrowid, True


def save_hiringcafe_job(path: Path, external_id: str, job: Job) -> bool:
    with connect_db(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM hiringcafe_queue WHERE external_id=?", (external_id,))
        if connection.execute("SELECT 1 FROM hiringcafe_jobs WHERE external_id=?", (external_id,)).fetchone():
            return False
        job_id, inserted = store_job(connection, job)
        connection.execute("INSERT INTO hiringcafe_jobs VALUES (?, ?)", (external_id, job_id))
        return inserted


def untracked_job(identifier):
    """Keep contact-only history eligible only for jobs explicitly released by the owner."""
    return f"""
        {untracked_application(identifier)}
        AND ({identifier} IN (SELECT job_id FROM {RELEASED}) OR (
            NOT EXISTS (SELECT 1 FROM tracking_changes WHERE ref=cast({identifier} AS TEXT))
            AND NOT EXISTS (SELECT 1 FROM contact_openings WHERE job_id={identifier}
                            AND (category='owner' OR state NOT IN ('suggested','reviewed')))
        ))
    """


def no_decision(identifier):
    return f"""NOT EXISTS(SELECT 1 FROM feedback WHERE job_id={identifier}
        AND (action!='later' OR job_id NOT IN (SELECT job_id FROM {RELEASED})))"""


def read_stored_jobs(path: Path, *, include_scored: bool = False, pick_date: str | None = None) -> Iterator[StoredJob]:
    with connect_db(path, read_only=True) as connection:
        connection.execute("BEGIN")
        check_schema(connection)
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            f"""
            SELECT jobs.*,
                   (:skip_scored AND EXISTS(SELECT 1 FROM job_scores WHERE job_id=jobs.id AND score_revision=:revision))
                   OR EXISTS(SELECT 1 FROM picks WHERE job_id=jobs.id AND {PICK_BLOCKS_RESELECTION})
                   OR EXISTS(SELECT 1 FROM stretch_picks WHERE job_id=jobs.id AND delivered_at IS NOT NULL)
                   OR NOT ({no_decision("jobs.id")})
                   OR NOT ({untracked_job("jobs.id")}) AS already_seen
            FROM jobs ORDER BY jobs.id
            """,
            {"skip_scored": not include_scored, "revision": SCORE_REVISION, "pick_date": pick_date},
        ).fetchall()
        from jobagent.pipeline.freshness import Inventory
        inventory = Inventory(connection)
    # End the read transaction before a caller starts screening this snapshot.
    names = [f.name for f in fields(Job)]
    for row in rows:
        row = inventory.dated(row)
        yield StoredJob(row["id"], Job(**{name: row[name] for name in names}),
                        row["first_seen_at"], bool(row["already_seen"]))


def today_since(day: date) -> str:
    return str(day - timedelta(days=14))


def reservation_time(pick):
    """Older receipts have only a delivery time. A link check can be much later."""
    return f"""coalesce((SELECT json_extract(counts,'$.reserved_at.' || {pick}.job_id)
                         FROM runs WHERE kind='inference' AND run_date={pick}.pick_date),
                        {pick}.delivered_at) AS reserved_at"""


def visible_jobs(connection, pick_date: str, now: datetime, job_id: int | None = None, *, unscored=True, policy=None):
    """Undecided deliveries still on Today. Repeat under the write lock before upgrading a score."""
    from jobagent.pipeline.availability import unconfirmed_pick
    from jobagent.pipeline.freshness import Inventory

    inventory = None

    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    rows = cursor.execute(f"""
        WITH shown AS (
            SELECT job_id,pick_date,rank,track,0 AS close,delivered_at FROM picks WHERE delivered_at IS NOT NULL
            UNION ALL
            SELECT job_id,pick_date,rank,NULL,1,delivered_at FROM stretch_picks WHERE delivered_at IS NOT NULL
        )
        SELECT j.*,coalesce(sp.track,s.track) track,sp.pick_date,sp.close,s.assessment,r.first_shown,
               CASE WHEN c.status='confirmed' THEN 'active' ELSE a.status END AS availability_status,a.reason AS link_reason,a.destination,{reservation_time("sp")}
        FROM shown sp JOIN jobs j ON j.id=sp.job_id
        LEFT JOIN {RELEASED} r ON r.job_id=j.id
        LEFT JOIN job_scores s ON s.rowid=(
            SELECT rowid FROM job_scores WHERE job_id=j.id
            ORDER BY score_revision DESC,julianday(scored_at) DESC,rowid DESC LIMIT 1
        )
        LEFT JOIN company_checks c ON c.job_id=j.id AND c.url=j.url
        LEFT JOIN job_availability a ON a.job_id=j.id AND a.url=j.url
        WHERE (:job IS NULL OR j.id=:job)
          AND sp.pick_date BETWEEN :since AND :day
          AND (NOT :unscored OR NOT EXISTS (SELECT 1 FROM job_scores WHERE job_id=j.id AND score_revision=:revision))
          AND (j.expires_at IS NULL OR j.expires_at>:now) AND (c.status='confirmed' OR a.status IS NOT 'closed')
          AND NOT EXISTS (SELECT 1 FROM feedback WHERE job_id=j.id AND action IN ('applied','skip'))
          AND {untracked_job("j.id")}
        ORDER BY sp.pick_date DESC,sp.close,sp.rank
    """, dict(job=job_id, day=pick_date, since=today_since(date.fromisoformat(pick_date)), now=now.timestamp(),
              unscored=unscored, revision=SCORE_REVISION))
    for row in rows:
        if row["pick_date"] != pick_date and row["availability_status"] == "unverified":
            if not policy:
                continue
            inventory = inventory or Inventory(connection)
            if not unconfirmed_pick(inventory.dated(row), policy, now, stretch=row["close"]):
                continue
        posting = Job(**{f.name: row[f.name] for f in fields(Job)})
        yield StoredJob(row["id"], posting, row["first_seen_at"], True), row["track"]


def save_job_score(
    path: Path,
    job_id: int,
    model: str,
    score: dict,
    *,
    refresh_unshown: bool = False,
    visible_at: datetime | None = None,
    expected_posting: Job | None = None,
    pick_date: str | None = None,
    on_saved: Callable[[sqlite3.Connection], None] | None = None,
) -> bool:
    with connect_db(path) as connection:
        if visible_at is not None:
            connection.execute("BEGIN IMMEDIATE")
            if not pick_date or not expected_posting:
                return False
            current = next(visible_jobs(connection, pick_date, visible_at, job_id), None)
            if not current or current[0].posting != expected_posting:
                return False
        cursor = connection.execute(
            f"""
            INSERT INTO job_scores (
                job_id, model, track, fit, work_alignment, years_required, work_mode, reason, evidence, flags, score_revision, assessment
            )
            SELECT :job_id, :model, :track, :fit, :work_alignment, :years_required, :work_mode,
                   :reason, :evidence, :flags, :revision, :assessment
            WHERE (:body IS NULL OR EXISTS (SELECT 1 FROM jobs WHERE id=:job_id AND raw_text=:body AND title=:title))
              AND (:allow_insert OR (
                NOT EXISTS (SELECT 1 FROM picks WHERE job_id = :job_id AND {PICK_BLOCKS_RESELECTION})
                AND NOT EXISTS (SELECT 1 FROM stretch_picks WHERE job_id = :job_id AND delivered_at IS NOT NULL)
                AND {no_decision(":job_id")}
                AND {untracked_job(":job_id")}
            ))
            ON CONFLICT (job_id, model, score_revision) DO UPDATE SET
                track = excluded.track,
                fit = excluded.fit,
                work_alignment = excluded.work_alignment,
                years_required = excluded.years_required,
                work_mode = excluded.work_mode,
                reason = excluded.reason,
                evidence = excluded.evidence,
                flags = excluded.flags,
                assessment = excluded.assessment,
                scored_at = excluded.scored_at
            WHERE :rescore
            """,
            {
                **score, "job_id": job_id, "model": model, "work_alignment": score.get("work_alignment"),
                "evidence": json.dumps(score["evidence"]), "flags": json.dumps(score["flags"]),
                "assessment": json.dumps(score.get("assessment", {})),
                "revision": SCORE_REVISION, "rescore": refresh_unshown and visible_at is None,
                "pick_date": pick_date,
                "allow_insert": visible_at is not None or (pick_date is None and not refresh_unshown),
                "body": expected_posting.raw_text if expected_posting else None,
                "title": expected_posting.title if expected_posting else None,
            },
        )
        if cursor.rowcount == 1:
            connection.execute("DELETE FROM triage_checkpoints WHERE job_id=?", (job_id,))
            if on_saved:
                on_saved(connection)
            return True
        return False


def card_job(path: Path, message_id: int) -> int | None:
    """Resolve an existing Discord card once, before opening any private controls."""
    with connect_db(path, read_only=True) as db:
        row = db.execute(f"""
            SELECT job_id FROM picks WHERE discord_message_id=?1 AND delivered_at IS NOT NULL
            UNION ALL SELECT job_id FROM stretch_picks WHERE discord_message_id=?1 AND delivered_at IS NOT NULL
            UNION ALL SELECT job_id FROM {RELEASED} WHERE message_id=?1
        """, (str(message_id),)).fetchone()
        return row[0] if row else None


SKIP_REASONS = {
    "too_senior": "Too senior",
    "too_junior": "Too junior",
    "wrong_work": "Wrong kind of work",
    "company": "Company",
    "location": "Location",
    "pay": "Pay",
    "other": "Other",
}


def save_discord_feedback(
    path: Path,
    *,
    job_id: int,
    interaction_id: str,
    action: str,
    reason: str | None = None,
    note: str | None = None,
) -> tuple[str, bool] | None:
    with connect_db(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        return save_feedback(connection, job_id, interaction_id, action, reason, note)


def save_feedback(connection, job_id, interaction_id, action, reason=None, note=None, stamp=None):
    """Single decision path for delivered picks. Caller holds BEGIN IMMEDIATE."""
    if not connection.execute(f"""SELECT 1 FROM picks WHERE job_id=?1 AND delivered_at IS NOT NULL
            UNION ALL SELECT 1 FROM stretch_picks WHERE job_id=?1 AND delivered_at IS NOT NULL
            UNION ALL SELECT 1 FROM {RELEASED} WHERE job_id=?1""",
                              (job_id,)).fetchone():
        return None
    replay = connection.execute(
        "SELECT action, job_id FROM feedback WHERE discord_interaction_id = ?", (interaction_id,),
    ).fetchone()
    if replay is not None:
        return (replay[0], False) if replay[1] == job_id else None
    previous = connection.execute(
        f"""SELECT action FROM latest_decisions WHERE job_id=?1
            AND id NOT IN (SELECT later FROM {RELEASED} WHERE job_id=?1 AND later IS NOT NULL)""", (job_id,),
    ).fetchone()
    if previous is not None and previous[0] in ("applied", "skip", action):
        return previous[0], False

    connection.execute(
        """
        INSERT INTO feedback (job_id, action, reason, note, discord_interaction_id, created_at)
        VALUES (?, ?, ?, ?, ?, coalesce(?, strftime('%Y-%m-%dT%H:%M:%fZ','now')))
        """,
        (job_id, action, reason, note, interaction_id, stamp),
    )
    return action, True


def check_schema(connection: sqlite3.Connection) -> None:
    version = _schema_version(connection)
    if version != SCHEMA_VERSION:
        raise DatabaseSchemaError(f"Expected database schema {SCHEMA_VERSION}, found {version}.")


def _schema_version(connection: sqlite3.Connection) -> int:
    return connection.execute("PRAGMA user_version").fetchone()[0]
