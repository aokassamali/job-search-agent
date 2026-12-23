"""Independent work and fit labels from stored jobs. Never write production decisions."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import random
import re
import sqlite3

from jobagent.applications import public_link
from jobagent.release import EXPOSED
from jobagent.db import SCORE_REVISION, connect_db
from jobagent.pipeline import availability, exclusions
from jobagent.pipeline.filters import filter_session, load_filter_policy
from jobagent.pipeline.selection import _passes_filters, selection_rules
from jobagent.pipeline.titles import words
from jobagent.pipeline.normalize import display_label


BATCH_SIZE = 5
DAILY_TARGET = 60
PILOT = 100
GOAL = 400


# Keep the visible record structurally separate from both model output and owner labels.
@dataclass(frozen=True)
class Example:
    job_id: int
    day: str
    slot: int
    company: str
    title: str
    url: str
    location: str
    raw_text: str
    receipt: str | None
    done: bool
    passed: bool

    @property
    def status(self):
        return "Passed" if self.passed else "Rated" if self.done else "Unrated"


def _example(row):
    snapshot = json.loads(row["snapshot"])
    for key in ("company", "title"):
        snapshot[key] = display_label(snapshot[key])
    return Example(row["job_id"], row["day"], row["slot"], **snapshot,
                   receipt=row["discord_message_id"], done=row["rated_at"] is not None, passed=bool(row["passed"]))


def _employer(name):
    key = words(name)
    return re.sub(r" (inc|incorporated|llc|corporation|corp|ltd|limited)$", "", key)


def employer_page(path, item):
    """One explicit, read-only lookup. Prefer a direct page already associated with this job."""
    if exclusions.load(path).check(item.company, item.title, item.raw_text).excluded:
        return None
    with connect_db(path, read_only=True) as db:
        urls = [item.url]
        urls.extend("https://" + key[8:] for key, in db.execute(
            "SELECT alias FROM job_aliases WHERE job_id=? AND alias GLOB 'tracker:*'", (item.job_id,)))
    candidates = list(dict.fromkeys(url for value in urls if (url := availability.review_url(value))))
    direct = [url for url in candidates if not availability.review_board(url)]
    # Don't choose between unrelated requisitions by title or invent URLs from company names.
    if len(direct) == 1:
        target = direct[0]
    else:
        target = availability.review_url(item.url)
    if not target:
        return None
    return availability.probe(target, item.title, datetime.now(UTC).timestamp(),
                              review_company=_employer(item.company))


def _split(company):
    # Stable across reruns and future draws. Group the same employer on one side.
    digest = sha256(("blind-v1/" + _employer(company)).encode()).digest()
    return "holdout" if int.from_bytes(digest[:8]) % 5 == 0 else "train"


def _candidates(db, day, policy, rules, now, *, limit=None):
    # Fetch just the sampling fields first. Inspect the full text of candidates
    # lazily, especially when the local inventory contains many thousands of rows.
    rows = db.execute(f"""
        SELECT j.id, s.track, s.fit, s.work_alignment, s.score_revision, s.years_required,
               json_extract(s.assessment,'$.criteria_version') AS version,
               json_type(s.assessment,'$.credential_block') IS NOT NULL AS blocked
        FROM jobs j LEFT JOIN job_scores s ON s.rowid=(
            SELECT rowid FROM job_scores WHERE job_id=j.id AND score_revision=:revision
            ORDER BY julianday(scored_at) DESC, rowid DESC LIMIT 1)
        WHERE (j.expires_at IS NULL OR j.expires_at>:now)
          AND NOT EXISTS(SELECT 1 FROM job_availability WHERE job_id=j.id AND url=j.url AND status='closed')
          AND j.id NOT IN ({EXPOSED} UNION SELECT job_id FROM feedback
                           UNION SELECT job_id FROM blind_reviews
                           UNION SELECT job_id FROM application_links WHERE job_id IS NOT NULL)
        ORDER BY j.id
    """, {"revision": SCORE_REVISION, "now": now.timestamp()}).fetchall()
    rng = random.Random("reviews/" + day)
    rng.shuffle(rows)
    groups = {"near": [], "miss": [], "unscored": []}
    for r in rows:
        if r["work_alignment"] is None:
            groups["unscored"].append(r)
        elif r["blocked"]:
            groups["miss"].append(r)
        elif r["track"] != "other" and rules.fit - 2 <= r["fit"] < rules.fit:
            groups["near"].append(r)
        elif r["track"] == "other" or r["fit"] < rules.fit or r["work_alignment"] < rules.alignment:
            groups["miss"].append(r)

    roles = {r[0] for r in db.execute("SELECT role_key FROM blind_reviews")}
    bodies = {r[0] for r in db.execute("SELECT content_hash FROM blind_reviews")}
    for company, title in db.execute(f"""
        SELECT company,title FROM jobs WHERE id IN (
            {EXPOSED} UNION SELECT job_id FROM feedback)
    """):
        roles.add(_employer(company) + "/" + words(title))

    seen = set()
    remaining = limit if limit is not None else len(rows)
    cutoff = now - timedelta(days=policy.max_age_days)
    # Two borderline examples, a broader miss, an unscored job, then a
    # random draw across all groups. Fill any shortages from the same pool.
    for group, target in (("near", 2), ("miss", 1), ("unscored", 1), ("all", remaining)):
        for candidate in groups.get(group, rows):
            if not target or not remaining:
                break
            job_id = candidate["id"]
            if job_id in seen:
                continue
            seen.add(job_id)
            row = db.execute("SELECT *, ? AS years_required FROM jobs WHERE id=?",
                             (candidate["years_required"], job_id)).fetchone()
            role = _employer(row["company"]) + "/" + words(row["title"])
            if role in roles or not row["raw_text"].strip() or not _passes_filters(row, policy, cutoff):
                continue
            url = public_link(row["url"])
            content = " ".join(row["raw_text"].casefold().split())
            digest = sha256(content.encode()).hexdigest()
            if not url or digest in bodies:
                continue
            roles.add(role)
            bodies.add(digest)
            yield row, candidate, role, digest, url
            target -= 1
            remaining -= 1


def _draw(db, day, policy, rules, now, offset, limit):
    chosen = []
    for row, candidate, role, digest, url in _candidates(db, day, policy, rules, now, limit=limit):
        snapshot = {k: row[k] for k in ("company", "title", "raw_text")}
        snapshot.update(location=row["location"] or "", url=url)
        # "other" stores fit=1 as a sentinel because the fit pass was skipped.
        fit = candidate["fit"] if candidate["track"] != "other" else None
        version = candidate["version"]
        chosen.append((row["id"], role, digest, json.dumps(snapshot, ensure_ascii=False), _split(row["company"]),
                       candidate["work_alignment"], fit, candidate["track"], candidate["score_revision"],
                       version if type(version) is int else None))
    rng = random.Random(f"reviews/{day}/{offset}")
    rng.shuffle(chosen)  # Do not reveal a job's group through its position.
    db.executemany("""INSERT INTO blind_reviews
        (day,slot,job_id,role_key,content_hash,snapshot,split,agent_work,agent_fit,agent_track,score_revision,criteria_version)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", [(day, i, *v) for i, v in enumerate(chosen, offset + 1)])


def _progress(db, day):
    return db.execute("""
        SELECT count(*) FILTER (WHERE independent=1),
               count(*) FILTER (WHERE independent=1 AND day=?1),
               count(*) FILTER (WHERE day=?1 AND rated_at IS NULL),
               coalesce(max(slot) FILTER (WHERE day=?1),0) FROM blind_reviews""", (day,)).fetchone()


def inventory(path, config, *, now=None):
    """Count today's pending and eligible unseen examples without reserving any."""
    now = now or datetime.now(UTC)
    policy = load_filter_policy(config, path)
    day = policy.pick_date(now)
    with connect_db(path, read_only=True) as db, filter_session():
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        total, _, pending, _ = _progress(db, day)
        unseen = sum(1 for _ in _candidates(db, day, policy, selection_rules(config), now))
        shortfall = max(0, GOAL - total - pending - unseen)
        return (f"Local inventory · {pending} pending today · {unseen} unseen eligible descriptions · "
                f"{shortfall} more needed for {GOAL} if all are usable")


def refill_due(path, day, previous):
    """Avoid polling all jobs after exhaustion. Existing WSL draws also need receipts."""
    with connect_db(path, read_only=True) as db:
        _, today, pending, slots = _progress(db, day)
        if today >= _target(db, day):
            return False
        if slots > previous.get("examples", 0):
            return True
        if pending:
            return False
        if "idle_at" not in previous:
            return True
        return latest_job(db) > previous["idle_at"]


def latest_job(db):
    return db.execute("SELECT coalesce(max(id),0) FROM jobs").fetchone()[0]


def _target(db, day):
    if db.execute("SELECT 1 FROM review_extensions WHERE day=?", (day,)).fetchone():
        return GOAL
    return DAILY_TARGET


def extend(path, day):
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        total, today, _, _ = _progress(db, day)
        if today < DAILY_TARGET or total >= GOAL:
            return False
        db.execute("INSERT OR IGNORE INTO review_extensions VALUES(?)", (day,))
        db.execute("""UPDATE runs SET counts=json_remove(counts,'$.idle_at')
                      WHERE run_date=? AND kind='reviews' AND status='succeeded'""", (day,))
        return True


def _queue(path, config, now, daily_target, *, single=False):
    """Extend today's queue atomically only once all current examples are resolved."""
    now = now or datetime.now(UTC)
    policy = load_filter_policy(config, path)
    day = policy.pick_date(now)
    with connect_db(path) as db, filter_session():
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        total, today, pending, slots = _progress(db, day)
        if single:
            # Continue across dates and interfaces. A Discord receipt does not mean rated.
            # Bypass jobs whose scores were exposed after the original draw.
            if total >= GOAL:
                return None
            row = db.execute(f"""SELECT * FROM blind_reviews WHERE rated_at IS NULL
                AND job_id NOT IN ({EXPOSED})
                ORDER BY day,slot LIMIT 1""").fetchone()
            if row:
                return _example(row)
            pending = 0
        target = _target(db, day)
        daily_target = max(target, daily_target)
        # After reaching the initial dataset goal, resume one ordinary set per new day.
        if total >= GOAL:
            limit = 0 if slots else BATCH_SIZE
        else:
            limit = min(BATCH_SIZE, daily_target - today, GOAL - total)
            if today < target:
                limit = min(limit, target - today)
        if not pending and limit > 0:
            _draw(db, day, policy, selection_rules(config), now, slots, limit)
        if single:
            row = db.execute("SELECT * FROM blind_reviews WHERE day=? AND slot=?", (day, slots+1)).fetchone()
            return _example(row) if row else None
        # Additional terminal practice beyond the daily target stays in WSL.
        return [_example(r) for r in db.execute("SELECT * FROM blind_reviews WHERE day=? ORDER BY slot", (day,))
                if today < daily_target or r["rated_at"]]


def batch(path, config, *, now=None, daily_target=DAILY_TARGET):
    return _queue(path, config, now, daily_target)


def next_example(path, config, *, now=None):
    """One blind rating at a time, with the same sampling groups as Discord."""
    return _queue(path, config, now, GOAL, single=True)


def by_id(path, job_id):
    with connect_db(path, read_only=True) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM blind_reviews WHERE job_id=?", (job_id,)).fetchone()
        return _example(row) if row else None


def link(path, job_id, message_id):
    with connect_db(path) as db:
        if not db.execute("""UPDATE blind_reviews SET discord_message_id=?1
            WHERE job_id=?2 AND (discord_message_id IS NULL OR discord_message_id=?1)""",
                          (str(message_id), job_id)).rowcount:
            raise ValueError("Review message no longer matches this example.")


def by_message(path, message_id):
    with connect_db(path, read_only=True) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM blind_reviews WHERE discord_message_id=?", (str(message_id),)).fetchone()
        return _example(row) if row else None


def linked_cards(path):
    """Small, ordered view of Discord progress, including unfinished cards from earlier days."""
    with connect_db(path, read_only=True) as db:
        return {int(receipt): (day, slot, done) for receipt, day, slot, done in db.execute("""
            SELECT discord_message_id, day, slot, rated_at IS NOT NULL FROM blind_reviews
            WHERE discord_message_id IS NOT NULL ORDER BY day, slot""")}


def answer(path, job_id):
    """For the owner's private edit form only. Keep scores off shared cards."""
    with connect_db(path, read_only=True) as db:
        return db.execute("""SELECT work,fit,coalesce(note,'') FROM blind_reviews
            WHERE job_id=? AND rated_at IS NOT NULL""", (job_id,)).fetchone()


def record(path, job_id, work=None, fit=None, note="", *, editing=None):
    """An explicit pass is neither a negative example nor a production Skip."""
    passed = work is None and fit is None
    if not passed and any(type(v) is not int or not 1 <= v <= 10 for v in (work, fit)):
        raise ValueError("Enter whole numbers from 1 to 10.")
    if not isinstance(note, str) or len(note) > 400:
        raise ValueError("Keep the optional note to 400 characters.")
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT day,independent,rated_at,work,fit,coalesce(note,'')
                            FROM blind_reviews WHERE job_id=?""", (job_id,)).fetchone()
        if not row:
            return "This job is not in the review queue."
        day, independent, rated_at = row[:3]
        # A role can become a real pick between the draw and the owner's answer.
        exposed = db.execute(f"""SELECT 1 FROM ({EXPOSED}) WHERE job_id=?1""", (job_id,)).fetchone()
        if exposed and independent:
            return "Kept your original blind rating because the job has since appeared on the shortlist."
        # Rate and Can't judge are first-write only, even if two forms were
        # opened before either saved. Only an explicit, current edit can replace a rating.
        if rated_at is not None and row[3] is None:
            return "Already passed. No scores recorded."
        if editing is not None:
            if passed or rated_at is None or row[3:] != editing:
                return "The rating changed. Reopen Full posting to edit the latest version."
        elif rated_at is not None:
            return "Already rated. Your scores are unchanged. Use Full posting to edit."
        blind = None if passed else int(not exposed and independent != 0)
        db.execute("""UPDATE blind_reviews SET work=?,fit=?,note=?,passed=?,independent=?,
            rated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?""",
                   (work, fit, (note.strip() or None) if not passed else None, passed, blind, job_id))
        total, today, pending, slots = _progress(db, day)
        if blind and editing is None:
            from jobagent.pipeline.annotations import offer
            offer(db, job_id, total)
        if passed:
            saved = "Passed for practice only. No scores recorded."
        elif blind:
            saved = f"Saved · work {work}/10 · résumé fit {fit}/10."
        else:
            saved = "Saved separately because a recommendation could have revealed a score."
        milestone = ""
        if total >= GOAL:
            milestone = " Initial collection target reached."
        elif today >= _target(db, day):
            milestone = " Daily target reached."
        return (f"{saved} {slots-pending}/{slots} reviewed for {day}. "
                f"Independent ratings · {today} for this day · {total} total (goal {GOAL})."
                f"{milestone} Application status unchanged.")


def export(path, split):
    """Export one partition. Never put model output in the training examples."""
    if split not in {"train", "holdout"}:
        raise ValueError("Choose train or holdout.")
    with connect_db(path, read_only=True) as db:
        for job_id, raw, work, fit, note in db.execute("""
            SELECT job_id,snapshot,work,fit,note FROM blind_reviews
            WHERE split=? AND independent=1 AND passed=0 ORDER BY day,slot""", (split,)):
            snapshot = json.loads(raw)
            yield {"job_id": job_id, **{k: snapshot[k] for k in ("company", "title", "raw_text")},
                   "work_alignment": work, "resume_fit": fit, "note": note}


def summary(path):
    with connect_db(path, read_only=True) as db:
        counts = dict(db.execute("""SELECT CASE WHEN passed THEN 'passed' WHEN rated_at IS NULL THEN 'pending'
            WHEN independent=0 THEN 'exposed' ELSE split END AS label,count(*) FROM blind_reviews GROUP BY label"""))
        regular, = db.execute("SELECT count(*) FROM card_ratings").fetchone()
        latest = db.execute("""SELECT day,count(rated_at),count(*) FROM blind_reviews
            GROUP BY day ORDER BY day DESC LIMIT 1""").fetchone()
        yield f"Blind labels · {counts.get('train', 0)} training · {counts.get('holdout', 0)} held out"
        total = counts.get("train", 0) + counts.get("holdout", 0)
        yield (f"Independent ratings · {total} total · {max(0, PILOT-total)} remaining to {PILOT} "
               f"· {max(0, GOAL-total)} remaining to {GOAL}")
        from jobagent.pipeline.annotations import progress
        yield progress(db)
        yield (f"Pending {counts.get('pending', 0)} · passed {counts.get('passed', 0)} · "
               f"exposed {counts.get('exposed', 0)} · regular card ratings {regular}")
        if latest:
            _, today, _, _ = _progress(db, latest[0])
            yield f"Latest review day · {latest[0]} · {latest[1]}/{latest[2]} reviewed · {today} independent"
        delivery = db.execute("""SELECT run_date,status,counts FROM runs WHERE kind='reviews'
                                 ORDER BY run_date DESC LIMIT 1""").fetchone()
        if delivery:
            total = json.loads(delivery[2]).get("examples")
            suffix = f" · {total} example" + ("" if total == 1 else "s") if total is not None else ""
            if delivery[1] == "failed":
                suffix = " · check review channel permissions and jobagent status"
            yield f"Discord reviews · {delivery[0]} · {delivery[1]}{suffix}"
        for label, owner, agent in (("Work", "work", "agent_work"), ("Fit", "fit", "agent_fit")):
            n, error = db.execute(f"""SELECT count({agent}),avg(abs({owner}-{agent})) FROM blind_reviews
                                      WHERE independent=1 AND split='train'""").fetchone()
            if n:
                yield f"{label} · saved agent vs. owner · mean absolute error {error:.2f}/10 (n={n}, training)"
        found, missed, extra = db.execute("""SELECT sum(fit>=7 AND agent_fit>=7), sum(fit>=7 AND agent_fit<7),
                                               sum(fit<7 AND agent_fit>=7)
            FROM blind_reviews WHERE split='train' AND independent=1 AND agent_fit IS NOT NULL""").fetchone()
        if found is not None:
            yield f"Fit at 7/10 · {found} agreed at or above cutoff · {missed} missed by agent · {extra} extra from agent"


def practice(path, config):
    """The terminal can continue past the Discord target up to the dataset goal."""
    print("Score interest in the duties and documented résumé fit separately. Ignore pay, location and willingness to apply.")
    while True:
        items = batch(path, config, daily_target=GOAL)
        pending = [r for r in items if not r.done]
        if not pending:
            with connect_db(path, read_only=True) as db:
                total = db.execute("SELECT count(*) FROM blind_reviews WHERE independent=1").fetchone()[0]
            print("Initial dataset goal reached." if total >= GOAL else "No eligible unseen descriptions available.")
            return
        for item in pending:
            text = f"{item.slot}/{len(items)} · {item.company} · {item.title}\n{item.url}\n{item.raw_text}"
            print("\n" + "".join(c for c in text if c.isprintable() or c == "\n"))
            if not _rate_in_terminal(path, item.job_id):
                return


def _rate_in_terminal(path, job_id):
    while True:
        try:
            answer = input("Work and fit (1–10), optional note, p to pass, q to pause > ").strip()
        except EOFError:
            return False
        if answer.lower() in ("q", ""):
            return False
        if answer.lower() == "p":
            print(record(path, job_id))
            return True
        fields = answer.split(maxsplit=2)
        try:
            work, fit = map(int, fields[:2])
            note = fields[2] if len(fields) > 2 else ""
            if len(note) > 400:
                print("Keep the optional note to 400 characters.")
                continue
            print(record(path, job_id, work, fit, note))
            return True
        except ValueError:
            print("Use two whole numbers from 1 to 10, such as 9 6.")
