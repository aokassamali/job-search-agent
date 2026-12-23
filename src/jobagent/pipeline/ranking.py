from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import json
import logging
from pathlib import Path
import sqlite3
from time import monotonic

from jobagent.db import SCORE_REVISION
from jobagent.pipeline.descriptions import qualification_inputs, role_description
from jobagent.pipeline.filters import FilterPolicy, application_effort
from jobagent.pipeline.matching import evidence_counts
from jobagent.pipeline.titles import words
from jobagent.providers import shortlist


@dataclass(frozen=True)
class ReviewInput:
    ids: tuple[int, ...]
    prompt: str
    checkable: tuple[int, ...] = ()

    @property
    def digest(self) -> str:
        return sha256(self.prompt.encode()).hexdigest()


def review_input(rows: list[sqlite3.Row], policy: FilterPolicy, targets: set[str], backend: str) -> ReviewInput:
    candidates = []
    checkable = []
    # The Codex CLI has no universal no-tools switch. Only trusted vocabulary,
    # numbers and enums can cross that boundary, never free text from a posting.
    methods = {"sql", "python", "statistics", "experimentation", "forecasting", "optimization",
               "econometrics", "financial modeling", "machine learning", "evaluation", "reporting"}
    vocabulary = sorted(methods.union(term for track in policy.tracks for term in track.description_terms))
    for row in rows:
        _, duties = qualification_inputs(role_description(row["raw_text"]))
        normalized = f" {words(duties)} "
        qualifications = [f" {words(quote)} " for quote in json.loads(row["evidence"])]
        candidate = {
            "id": row["id"], "track": row["track"], "resume_fit": row["fit"],
            "work_alignment": row["work_alignment"], "required_years": row["years_required"],
            "application_effort": application_effort(row["url"], row["ats"] or row["source"])[1],
            "target_employer": words(row["company"]) in targets,
            "duties_mentioned": [term for term in vocabulary if f" {term} " in normalized],
            "topics_in_reviewed_qualifications": [
                term for term in vocabulary if any(f" {term} " in q for q in qualifications)
            ],
        }
        assessment = json.loads(row["assessment"])
        # Optional post-selection notes must never influence a later ranking.
        checks = [] if assessment.get("scorer") else assessment.get("checks", [])
        if checks:
            # No free text, résumé IDs, or user-supplied labels from the assessment leave the machine.
            candidate["evidence_counts"] = evidence_counts(checks)
            checkable.append(row["id"])
        if backend == "claude_cli":
            candidate.update(title=row["title"], description=row["raw_text"])
        candidates.append(candidate)
    prompt = shortlist.INSTRUCTIONS + "\nFinalists in local order\n" + json.dumps(candidates, ensure_ascii=False)
    return ReviewInput(tuple(row["id"] for row in rows), prompt, tuple(checkable))


def reserve_review(conn: sqlite3.Connection, backend: str, daily_limit: int, request: ReviewInput,
                   pick_date: str, call_day: str) -> tuple[int, str, tuple[int, ...]]:
    """Reserve before dispatch. Crashed attempts still consume their allowance."""
    key = (pick_date, SCORE_REVISION, backend, request.digest)
    previous = conn.execute("""
        SELECT id, outcome, ranked_ids FROM shortlist_reviews
        WHERE pick_date=? AND score_revision=? AND provider=? AND prompt_hash=?
    """, key).fetchone()
    if previous:
        review_id, outcome, order = previous
        if outcome == "pending":
            outcome = "prior review interrupted"
            conn.execute("UPDATE shortlist_reviews SET outcome=? WHERE id=?", (outcome, review_id))
        return review_id, outcome, tuple(json.loads(order)) if order else request.ids
    used, = conn.execute("SELECT COUNT(*) FROM shortlist_reviews WHERE call_day=?", (call_day,)).fetchone()
    outcome = "pending" if used < daily_limit else "daily call limit reached"
    saved = conn.execute("""
        INSERT INTO shortlist_reviews(pick_date, score_revision, provider, prompt_hash, candidate_ids, call_day, outcome)
        VALUES(?,?,?,?,?,?,?)
    """, (*key, json.dumps(request.ids), call_day if outcome == "pending" else None, outcome))
    return saved.lastrowid, outcome, request.ids


def run_review(backend: str, request: ReviewInput) -> tuple[str, tuple[int, ...], int, tuple[int, ...]]:
    schema = {
        "type": "object", "additionalProperties": False, "required": ["order"],
        "properties": {"order": {"type": "array", "minItems": len(request.ids), "maxItems": len(request.ids),
                                 "items": {"type": "integer", "enum": list(request.ids)}}},
    }
    if request.checkable:
        schema["properties"]["verify"] = {
            "type": "array", "maxItems": len(request.checkable),
            "items": {"type": "integer", "enum": list(request.checkable)},
        }
        schema["required"].append("verify")
    flagged = ()
    started = monotonic()
    try:
        value = shortlist.complete(backend, request.prompt, schema)
        order = value.get("order")
        verify = value.get("verify", [])
        if (set(value) != set(schema["required"]) or not isinstance(order, list) or len(order) != len(request.ids)
                or not isinstance(verify, list) or any(type(i) is not int or i not in request.checkable for i in verify)
                or len(set(verify)) != len(verify)
                or any(type(i) is not int for i in order) or set(order) != set(request.ids)):
            raise shortlist.ReviewFailure("invalid response")
        outcome, ordered = "ranked", tuple(order)
        flagged = tuple(verify)
    except shortlist.ReviewFailure as failure:
        outcome, ordered = str(failure), request.ids
    except OSError:
        outcome, ordered = "CLI unavailable", request.ids
    return outcome, ordered, round((monotonic() - started) * 1000), flagged


def trace_review(db_path: Path, backend: str, request: ReviewInput, outcome: str,
                 ordered: tuple[int, ...], latency_ms: int, flagged: tuple[int, ...]) -> None:
    output = {"order": ordered}
    if request.checkable:
        output["verify"] = flagged
    event = dict(stage="shortlist", model=backend, job_ids=request.ids, prompt_hash=request.digest,
                 latency_ms=latency_ms, output=output if outcome == "ranked" else None,
                 error=None if outcome == "ranked" else outcome)
    try:
        folder = db_path.parent / "traces"
        folder.mkdir(exist_ok=True)
        with (folder / f"{datetime.now(UTC).date()}.jsonl").open("a", encoding="utf-8") as trace:
            trace.write(json.dumps(event) + "\n")
    except OSError:
        logging.getLogger(__name__).warning("Could not append the shortlist trace. The review is recorded in SQLite.")


def ranking_note(conn: sqlite3.Connection, pick_date: str) -> str | None:
    rows = conn.execute("""
        SELECT provider, outcome, verify_ids FROM shortlist_reviews WHERE pick_date=:day AND score_revision=:revision
        AND outcome!='pending' AND candidate_ids=(
            SELECT candidate_ids FROM shortlist_reviews WHERE pick_date=:day AND score_revision=:revision
            AND outcome!='pending' ORDER BY id DESC LIMIT 1
        ) ORDER BY id
    """, {"day": pick_date, "revision": SCORE_REVISION}).fetchall()
    if not rows:
        return None
    provider, outcome, flagged = rows[-1]
    note = f"Finalists ranked by {provider}" if outcome == "ranked" else "Used local ranking"
    if ids := json.loads(flagged):
        note += ". Double-check qualification evidence for " + ", ".join(f"job {i}" for i in ids)
    failures = [f"{name} {result}" for name, result, _ in rows if result != "ranked"]
    return note + (" (" + ", ".join(failures) + ")" if failures else "") + "."
