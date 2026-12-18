"""Independent work and fit labels from stored jobs. Never write production decisions."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import random
import re
import sqlite3

from jobagent.applications import public_link
from jobagent.db import SCORE_REVISION, connect_db
from jobagent.pipeline.filters import filter_session, load_filter_policy
from jobagent.pipeline.selection import _passes_filters, selection_rules
from jobagent.pipeline.titles import words


DAILY = 5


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


def _example(row):
    return Example(row["job_id"], row["day"], row["slot"], **json.loads(row["snapshot"]),
                   receipt=row["discord_message_id"], done=bool(row["rated_at"]))


def _employer(name):
    key = words(name)
    return re.sub(r" (inc|incorporated|llc|corporation|corp|ltd|limited)$", "", key)


def _split(company):
    # Stable across reruns and future draws. Group the same employer on one side.
    digest = sha256(("blind-v1/" + _employer(company)).encode()).digest()
    return "holdout" if int.from_bytes(digest[:8]) % 5 == 0 else "train"


def _draw(db, day, policy, rules, now):
    # Fetch just the sampling fields first. Inspect the full text of candidates
    # lazily, especially when the local inventory contains many thousands of rows.
    rows = db.execute("""
        SELECT j.id, s.track, s.fit, s.work_alignment, s.score_revision, s.years_required,
               json_extract(s.assessment,'$.criteria_version') AS version
        FROM jobs j LEFT JOIN job_scores s ON s.rowid=(
            SELECT rowid FROM job_scores WHERE job_id=j.id AND score_revision=:revision
            ORDER BY julianday(scored_at) DESC, rowid DESC LIMIT 1)
        WHERE (j.expires_at IS NULL OR j.expires_at>:now)
          AND NOT EXISTS(SELECT 1 FROM job_availability WHERE job_id=j.id AND url=j.url AND status='closed')
          AND j.id NOT IN (SELECT job_id FROM picks UNION SELECT job_id FROM stretch_picks
                           UNION SELECT job_id FROM feedback UNION SELECT job_id FROM card_ratings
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
        elif r["track"] != "other" and rules.fit - 2 <= r["fit"] < rules.fit:
            groups["near"].append(r)
        elif r["track"] == "other" or r["fit"] < rules.fit or r["work_alignment"] < rules.alignment:
            groups["miss"].append(r)

    roles = {r[0] for r in db.execute("SELECT role_key FROM blind_reviews")}
    bodies = {r[0] for r in db.execute("SELECT content_hash FROM blind_reviews")}
    for company, title in db.execute("""
        SELECT company,title FROM jobs WHERE id IN (
            SELECT job_id FROM picks UNION SELECT job_id FROM stretch_picks UNION SELECT job_id FROM feedback
            UNION SELECT job_id FROM card_ratings)
    """):
        roles.add(_employer(company) + "/" + words(title))

    seen, chosen = set(), []
    cutoff = now - timedelta(days=policy.max_age_days)
    # Two borderline examples, a broader miss, an unscored job, then a
    # random draw across all groups. Fill any shortages from the same pool.
    for group, target in (("near", 2), ("miss", 1), ("unscored", 1), ("all", DAILY)):
        for candidate in groups.get(group, rows):
            if not target or len(chosen) == DAILY:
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
            snapshot = {k: row[k] for k in ("company", "title", "raw_text")}
            snapshot.update(location=row["location"] or "", url=url)
            # "other" stores fit=1 as a sentinel because the fit pass was skipped.
            fit = candidate["fit"] if candidate["track"] != "other" else None
            version = candidate["version"]
            chosen.append((job_id, role, digest, json.dumps(snapshot, ensure_ascii=False), _split(row["company"]),
                           candidate["work_alignment"], fit, candidate["track"], candidate["score_revision"],
                           version if type(version) is int else None))
            roles.add(role)
            bodies.add(digest)
            target -= 1
    rng.shuffle(chosen)  # Do not reveal a job's group through its position.
    db.executemany("""INSERT INTO blind_reviews
        (day,slot,job_id,role_key,content_hash,snapshot,split,agent_work,agent_fit,agent_track,score_revision,criteria_version)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", [(day, i, *v) for i, v in enumerate(chosen, 1)])


def batch(path, config, *, now=None):
    now = now or datetime.now(UTC)
    policy = load_filter_policy(config)
    day = policy.pick_date(now)
    with connect_db(path) as db, filter_session():
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM blind_reviews WHERE day=?", (day,)).fetchone():
            _draw(db, day, policy, selection_rules(config), now)
        return [_example(r) for r in db.execute("SELECT * FROM blind_reviews WHERE day=? ORDER BY slot", (day,))]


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


def record(path, job_id, work=None, fit=None, note=""):
    """An explicit pass is neither a negative example nor a production Skip."""
    passed = work is None and fit is None
    if not passed and any(type(v) is not int or not 1 <= v <= 10 for v in (work, fit)):
        raise ValueError("Enter whole numbers from 1 to 10.")
    if not isinstance(note, str) or len(note) > 400:
        raise ValueError("Keep the optional note to 400 characters.")
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT day,work,independent FROM blind_reviews WHERE job_id=?", (job_id,)).fetchone()
        if not row:
            return "This job is not in the review queue."
        day, previous, independent = row
        if passed and previous is not None:
            return "Already rated. Your scores are unchanged."
        # A role can become a real pick between the draw and the owner's answer.
        exposed = db.execute("""SELECT 1 FROM picks WHERE job_id=?1
            UNION ALL SELECT 1 FROM stretch_picks WHERE job_id=?1
            UNION ALL SELECT 1 FROM card_ratings WHERE job_id=?1""", (job_id,)).fetchone()
        if exposed and independent:
            return "Kept your original blind rating because the job has since appeared on the shortlist."
        blind = None if passed else int(not exposed and independent != 0)
        db.execute("""UPDATE blind_reviews SET work=?,fit=?,note=?,passed=?,independent=?,
            rated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?""",
                   (work, fit, (note.strip() or None) if not passed else None, passed, blind, job_id))
        count, total = db.execute("SELECT count(rated_at),count(*) FROM blind_reviews WHERE day=?", (day,)).fetchone()
        if passed:
            saved = "Passed for practice only. No scores recorded."
        elif blind:
            saved = f"Saved · work {work}/10 · résumé fit {fit}/10."
        else:
            saved = "Saved separately because a recommendation could have revealed a score."
        return f"{saved} {count}/{total} reviewed for {day}. Application status unchanged."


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
        yield (f"Pending {counts.get('pending', 0)} · passed {counts.get('passed', 0)} · "
               f"exposed {counts.get('exposed', 0)} · regular card ratings {regular}")
        if latest:
            yield f"Latest batch · {latest[0]} · {latest[1]}/{latest[2]} reviewed"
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
        found, missed, extra = db.execute("""SELECT sum(fit>=8 AND agent_fit>=8), sum(fit>=8 AND agent_fit<8),
                                               sum(fit<8 AND agent_fit>=8)
            FROM blind_reviews WHERE split='train' AND independent=1 AND agent_fit IS NOT NULL""").fetchone()
        if found is not None:
            yield f"Fit at 8/10 · {found} agreed strong · {missed} missed by agent · {extra} extra from agent"


def practice(path, config):
    """Optional terminal access to the same daily draw, with no external calls."""
    reviews = batch(path, config)
    pending = [r for r in reviews if not r.done]
    if not pending:
        print("No reviews remaining today." if reviews else "No eligible unseen descriptions available.")
        return
    print("Score interest in the duties and documented résumé fit separately. Ignore pay, location and willingness to apply.")
    for item in pending:
        text = f"{item.slot}/{len(reviews)} · {item.company} · {item.title}\n{item.url}\n{item.raw_text}"
        print("\n" + "".join(c for c in text if c.isprintable() or c == "\n"))
        while True:
            try:
                answer = input("Work and fit (1–10), optional note, p to pass, q to pause > ").strip()
            except EOFError:
                return
            if answer.lower() in ("q", ""):
                return
            try:
                if answer.lower() == "p":
                    print(record(path, item.job_id))
                else:
                    fields = answer.split(maxsplit=2)
                    work, fit = map(int, fields[:2])
                    note = fields[2] if len(fields) > 2 else ""
                    if len(note) > 400:
                        print("Keep the optional note to 400 characters.")
                        continue
                    print(record(path, item.job_id, work, fit, note))
                break
            except ValueError:
                print("Use two whole numbers from 1 to 10, such as 9 6.")
