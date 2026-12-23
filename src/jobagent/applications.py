"""Private application history. Match public links locally without visiting them."""

from dataclasses import dataclass
from datetime import datetime
import ipaddress
import re
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit


_TRACKING = {"gh_src", "lever-source", "lever-origin", "source", "referrer", "trk",
             "trackingid", "refid", "gclid", "fbclid", "ashby_jid_source"}
_PRIVATE = re.compile(r"token|session|password|secret|signature|credential|email|access_key|"
                      r"^(?:code|auth|key|sig|jwt|oauth|state|applicant|candidate|invite)$", re.I)
_UUID = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"


def public_link(value: str) -> str | None:
    """Keep job identity parameters. Reject private, ambiguous and non-posting links."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1]
    if not value or len(value) > 2048 or re.search(r"[\s<>\\\x00-\x1f\x7f]", value):
        return None
    try:
        p = urlsplit(value)
        host = (p.hostname or "").rstrip(".").encode("idna").decode().lower()
        if (p.scheme not in {"http", "https"} or p.username is not None or p.port not in (None, 80, 443)
                or "." not in host or not re.fullmatch(r"[a-z0-9.-]+", host) or host.endswith((".local", ".localhost"))):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            pass
        pairs = parse_qsl(p.query, keep_blank_values=True, max_num_fields=80)
    except (ValueError, UnicodeError):
        return None
    path = p.path.rstrip("/")
    if (re.search(r"/(?:login|sign[-_]?in|oauth|auth|reset-password|magic-link|candidate-home)(?:/|$)",
                  unquote(path), re.I) or any(_PRIVATE.search(k) for k, _ in pairs)):
        return None
    # Some job boards store the posting ID in the fragment route.
    fragment = p.fragment if p.fragment.startswith(("/", "!/")) else ""
    if fragment and (_PRIVATE.search(unquote(fragment)) or
                     re.search(r"(?:[?&])(?:auth|code|key|sig|jwt|state)=", unquote(fragment), re.I)):
        return None
    params = [(k, v) for k, v in pairs if not k.lower().startswith("utm_") and k.lower() not in _TRACKING]
    if host in {"freehire.me", "www.freehire.me"} and path.startswith("/api/v1/go/"):
        host, params = "freehire.me", []
    elif host in {"boards.greenhouse.io", "job-boards.greenhouse.io"} and re.fullmatch(r"/[^/]+/jobs/\d+", path):
        host, params = "job-boards.greenhouse.io", []
    elif host in {"jobs.lever.co", "jobs.ashbyhq.com"} and re.fullmatch(
            rf"/[^/]+/{_UUID}(?:/apply|/application)?", path, re.I):
        path, params = "/".join(path.split("/")[:3]), []
    elif host in {"linkedin.com", "www.linkedin.com"}:
        match = re.fullmatch(r"/jobs/view/(?:.*-)?(\d+)", path)
        if match:
            host, path, params = "www.linkedin.com", f"/jobs/view/{match[1]}", []
        elif path.startswith("/jobs/") and re.fullmatch(r"\d+", dict(params).get("currentJobId", "")):
            host, path, params = "www.linkedin.com", "/jobs/view/" + dict(params)["currentJobId"], []
    elif host in {"indeed.com", "www.indeed.com"} and path in {"/viewjob", "/m/viewjob"}:
        if re.fullmatch(r"[a-z0-9]+", dict(params).get("jk", ""), re.I):
            host, path, params = "www.indeed.com", "/viewjob", [("jk", dict(params)["jk"])]
    elif host == "hiringcafe.com" and path.startswith("/job/"):
        params = []
    if not params and not fragment and path.lower() in ("", "/jobs", "/careers", "/apply", "/search"):
        return None
    return urlunsplit((p.scheme, host, path, urlencode(sorted(params)), fragment))


def _key(url):
    return "tracker:" + url.split("://", 1)[1]


def _apply(db, job_id, stamp=None):
    return db.execute("""
        INSERT INTO feedback(job_id, action, created_at)
        SELECT ?, 'applied', COALESCE(?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        WHERE NOT EXISTS (SELECT 1 FROM feedback WHERE job_id=? AND action='applied')
    """, (job_id, stamp, job_id)).rowcount


def index_link(db, job_id, value):
    """A later feed or a verified redirect can join a previously pasted link."""
    url = public_link(value)
    if not url:
        return False
    key = _key(url)
    db.execute("INSERT OR IGNORE INTO job_aliases(alias,job_id) VALUES (?,?)", (key, job_id))
    row = db.execute(
        "SELECT applied_at FROM application_links WHERE link_key=? AND job_id IS NULL", (key,)
    ).fetchone()
    if not row:
        return False
    _apply(db, job_id, row[0])
    # An outcome entered while the URL was unresolved follows the existing application.
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='application_events'").fetchone():
        db.execute("UPDATE application_events SET ref=? WHERE ref=?", (str(job_id), key))
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='tracking_changes'").fetchone():
        db.execute("UPDATE tracking_changes SET ref=? WHERE ref=?", (str(job_id), key))
        db.execute("UPDATE OR IGNORE older_applications SET ref=? WHERE ref=?", (str(job_id), key))
        db.execute("DELETE FROM older_applications WHERE ref=?", (key,))
    db.execute("UPDATE application_links SET job_id=? WHERE link_key=?", (job_id, key))
    return True


def upgrade(db):
    db.execute("""CREATE TABLE IF NOT EXISTS application_links (
        link_key TEXT PRIMARY KEY, url TEXT NOT NULL,
        job_id INTEGER REFERENCES jobs(id),
        applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    ) STRICT""")
    db.execute("CREATE INDEX IF NOT EXISTS application_by_job ON application_links(job_id,applied_at)")
    db.execute("""CREATE TABLE IF NOT EXISTS card_ratings (
        job_id INTEGER PRIMARY KEY REFERENCES jobs(id), work INTEGER NOT NULL CHECK(work BETWEEN 1 AND 10),
        fit INTEGER NOT NULL CHECK(fit BETWEEN 1 AND 10), rated_at TEXT NOT NULL,
        agent_work INTEGER, agent_fit INTEGER
    ) STRICT""")
    # Backfill links only. Previous Applied actions are already authoritative.
    for job_id, url in db.execute("""SELECT id,url FROM jobs
             UNION ALL SELECT job_id,destination FROM job_availability WHERE status='active'"""):
        index_link(db, job_id, url)
    for job_id, alias in db.execute("SELECT job_id, alias FROM job_aliases WHERE alias GLOB 'url:*'"):
        index_link(db, job_id, "https://" + alias[4:])


@dataclass(frozen=True)
class Logged:
    added: int
    duplicate: int

    def summary(self):
        return f"Applications saved · {self.added} new · {self.duplicate} already recorded"


def log_links(path, raw, *, now=None):
    from jobagent.db import connect_db

    links = []
    for n, line in enumerate(raw.splitlines(), 1):
        if line.strip():
            if not (url := public_link(line)):
                raise ValueError(f"Check line {n}. Use one public job URL per line. No changes saved.")
            links.append(url)
    if not links:
        raise ValueError("Paste at least one public job link.")
    stamp = now.isoformat() if now else None
    added = 0
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        for url in links:
            key = _key(url)
            known = db.execute("SELECT job_id FROM job_aliases WHERE alias=?", (key,)).fetchone()
            if known and not _apply(db, known[0], stamp):
                continue
            added += db.execute(
                """INSERT OR IGNORE INTO application_links(link_key,url,job_id,applied_at)
                   VALUES (?,?,?,coalesce(?,strftime('%Y-%m-%dT%H:%M:%fZ','now')))""",
                (key, url, known[0] if known else None, stamp),
            ).rowcount
    return Logged(added, len(links) - added)


@dataclass(frozen=True)
class Entry:
    date: str
    company: str
    title: str
    url: str


def history(path):
    """One row per applied posting, including older Discord actions and off-agent jobs."""
    from jobagent.db import connect_db

    with connect_db(path, read_only=True) as db:
        rows = db.execute("""
            SELECT min(f.created_at) AS stamp, display_label(j.company), display_label(j.title),
                   COALESCE((SELECT url FROM application_links WHERE job_id=j.id ORDER BY applied_at LIMIT 1),
                            j.url) AS url
            FROM feedback f
            JOIN jobs j ON f.job_id=j.id WHERE f.action='applied' GROUP BY j.id
            UNION ALL SELECT applied_at,'','',url FROM application_links WHERE job_id IS NULL
            ORDER BY stamp DESC,url
        """)
        entries = []
        for stamp, company, title, raw in rows:
            url = public_link(raw) or ""
            day = datetime.fromisoformat(stamp).astimezone().date().isoformat()
            entries.append(Entry(day, company or urlsplit(url).hostname or "External", title, url))
        return entries


def rate_card(path, job_id, work, fit):
    """Explicit labels for later evaluation. Rating never marks a job applied or skipped."""
    from jobagent.db import SCORE_REVISION, connect_db
    from jobagent.release import RELEASED

    if any(type(x) is not int or not 1 <= x <= 10 for x in (work, fit)):
        raise ValueError("Use whole numbers from 1 to 10.")
    with connect_db(path) as db:
        return bool(db.execute(f"""
            INSERT INTO card_ratings(job_id, work, fit, rated_at, agent_work, agent_fit)
            SELECT card.job_id, ?2, ?3, strftime('%Y-%m-%dT%H:%M:%fZ','now'), s.work_alignment, s.fit
            FROM (
                SELECT job_id, score_revision FROM picks WHERE job_id=?1 AND delivered_at IS NOT NULL
                UNION ALL SELECT job_id, NULL FROM stretch_picks WHERE job_id=?1 AND delivered_at IS NOT NULL
                UNION ALL SELECT job_id, revision FROM {RELEASED} WHERE job_id=?1
                    AND NOT EXISTS(SELECT 1 FROM picks WHERE job_id=?1 AND delivered_at IS NOT NULL)
            ) card LEFT JOIN job_scores s ON s.rowid=(
                SELECT rowid FROM job_scores WHERE job_id=card.job_id
                AND (score_revision IN (card.score_revision,?4) OR card.score_revision IS NULL)
                ORDER BY score_revision=?4 DESC,julianday(scored_at) DESC,rowid DESC LIMIT 1
            )
            WHERE true
            ON CONFLICT(job_id) DO UPDATE SET work=excluded.work,fit=excluded.fit,rated_at=excluded.rated_at
        """, (job_id, work, fit, SCORE_REVISION)).rowcount)
