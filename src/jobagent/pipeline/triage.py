from collections import Counter
from collections.abc import Callable, Collection
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
import json
import re
import sqlite3
from math import ceil
from pathlib import Path
from textwrap import shorten
from time import monotonic
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from jobagent.db import SCORE_REVISION, connect_db, save_job_score, serialized_stage
from jobagent.pipeline.descriptions import (
    evidence_sentences,
    experience_requirement,
    experience_requirements,
    operations_research_title,
    work_ceiling,
)
from jobagent.pipeline.filters import (
    EligibilityDecision, TrackRule, filter_database, load_filter_policy,
)
from jobagent.pipeline.fit import classical_fit, hybrid_fit, named_skill_gap as _named_skill_gap
from jobagent.pipeline.matching import EvidenceIndex, Requirements, fact_excerpt, work_excerpt
from jobagent.pipeline.qualifications import (
    CRITERIA_VERSION, credential_gap, documented_degree, documented_years, gap_category, method_gap,
    missing_ownership, relevance, specialist_gap,
)
from jobagent.pipeline.freshness import freshness, row_age
from jobagent.pipeline.selection import selection_pool, selection_rules, verify_finalists
from jobagent.providers.local import CompletionTimeout, ContextLimit, LocalModel, LocalModelError, OutputLimit, local_base_url


class WorkAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    track: Literal["da", "ds", "mle", "biz", "other"]
    work_mode: Literal["remote", "hybrid", "onsite"] | None
    reason: str = Field(min_length=1, max_length=160)
    work_alignment: int = Field(ge=1, le=10)


class RequirementAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    requirement: int
    resume_id: str | None
    supporting_ids: list[str] = Field(default_factory=list, max_length=2)
    # A prose explanation of why the candidate qualifies can otherwise count as a gap.
    material_gap: Literal["credential", "tenure", "method", "tool", "scope", "ownership", "other"] | None


class QualificationAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    checks: list[RequirementAssessment] = Field(min_length=1, max_length=6)


class EvidenceVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    supported: bool
    reason: str = Field(min_length=1, max_length=160)

    @property
    def support(self) -> str:
        return "meets" if self.supported else "missing"


class ScopeVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    support: Literal["missing", "partial", "meets", "exceeds"]
    reason: str = Field(min_length=1, max_length=160)


class EvidenceReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    verdicts: list[EvidenceVerdict] = Field(min_length=1, max_length=6)


class ScopeReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    uncovered_requirement: str | None = None
    verdicts: list[ScopeVerdict] = Field(min_length=1, max_length=6)


class FactSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    matches: list[list[str]] = Field(min_length=1, max_length=2)


@dataclass(frozen=True)
class TriageSettings:
    base_url: str
    model: str | None
    parallel_slots: int
    maximum_required_years: float


@dataclass(frozen=True)
class TriageRun:
    queued: int
    scored: int
    failed: tuple[tuple[int, str], ...]
    calls: int = 0
    invalid: int = 0
    shortlist_full: bool = False
    screened_rechecks: int = 0
    skipped_rechecks: int = 0
    skip_reasons: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class CandidateProfile:
    facts: dict[str, str]
    goals: tuple[str, ...]
    professional_experience_years: float | None
    origins: dict[str, str] = field(default_factory=dict)


def _origin(bullet):
    kind = bullet.get("provenance") or bullet.get("kind") or bullet.get("section") or ""
    context = str(kind).replace("_", " ") + " " + bullet["text"][:110] + " " + str(bullet.get("role") or "")
    for label, pattern in (
        ("Independent project", r"independent project|personal project|selected projects|^\s*projects?\b"),
        ("Internship", r"\bintern(?:ship)?\b"),
        ("Education", r"^\s*education\b|\bdegree program\b"),
        ("Advisory", r"\badvis(?:ory|er|or)\b"),
        ("Employment", r"\b(?:employment|professional experience|work experience)\b|^\s*experience\b"),
    ):
        if re.search(pattern, context, re.I):
            return label
    return "Resume"


def load_profile(path: Path) -> CandidateProfile:
    data = json.loads(path.read_text(encoding="utf-8"))
    bullets = data.get("bullets") if isinstance(data, dict) else None
    if not isinstance(bullets, list) or not bullets:
        raise ValueError(f"{path} must contain a nonempty bullets list with id and text fields.")
    profile, origins = {}, {}
    for bullet in bullets:
        if not isinstance(bullet, dict):
            raise ValueError("Each resume bullet must contain an id and text.")
        identifier, text = bullet.get("id"), bullet.get("text")
        if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 64:
            raise ValueError("A resume bullet has a missing or invalid id.")
        if identifier in profile or not isinstance(text, str) or not text.strip():
            raise ValueError("Resume bullets must have unique ids and nonempty text.")
        profile[identifier] = " ".join(text.split())
        origins[identifier] = " · ".join(dict.fromkeys(str(v).strip() for v in
            (_origin(bullet), bullet.get("organization"), bullet.get("role")) if isinstance(v, str) and v.strip()))
    goals = data.get("goals", [])
    if not isinstance(goals, list) or any(not isinstance(goal, str) or not goal.strip() for goal in goals):
        raise ValueError("Resume profile goals must be a list of nonempty strings.")
    years = data.get("professional_experience_years")
    if years is None:
        years = data.get("experience_years_upper_bound")
    if years is not None and (type(years) not in (int, float) or not 0 <= years <= 80):
        raise ValueError("Resume profile experience years must be a number from 0 to 80.")
    return CandidateProfile(profile, tuple(" ".join(goal.split())[:240] for goal in goals[:5]), years, origins)


@serialized_stage
def triage_database(
    db_path: Path,
    config_path: Path,
    profile_path: Path,
    *,
    limit: int | None = None,
    rescore: bool = False,
    all_eligible: bool = False,
    now: datetime | None = None,
    server: Callable[[TriageSettings], AbstractContextManager] | None = None,
    report_calls: Callable[[int, int], None] | None = None,
    report_score: Callable[[bool, bool, int, sqlite3.Connection], None] | None = None,
    rechecks_only: bool = False,
    fresh_only: bool = False,
    report_recheck: Callable[[int, int, dict], None] | None = None,
    skip_ids: Collection[int] = (),
    report_deferred: Callable[[int, str], None] | None = None,
) -> TriageRun:
    policy = load_filter_policy(config_path)
    now = now or datetime.now(UTC)
    pick_date = policy.pick_date(now)
    rules = selection_rules(config_path)
    def work_floor(posting):
        return policy.alignment_floor(posting.location, posting.raw_text, posting.salary_bands, rules.alignment)

    candidates = []
    for candidate in filter_database(db_path, policy, now=now, include_scored=rescore):
        item = candidate.job
        if not candidate.eligible or item.id in skip_ids or (rechecks_only and not item.recheck):
            continue
        if item.recheck and item.previous_work is not None and item.previous_work < work_floor(item.posting):
            continue
        candidates.append(candidate)
    if any(c.job.recheck for c in candidates):
        with connect_db(db_path, read_only=True) as db:
            closed = {r[0] for r in db.execute("""
                SELECT j.id FROM jobs j JOIN job_availability a ON j.id=a.job_id AND j.url=a.url
                WHERE a.status='closed' AND a.retry_after>?
            """, (now.timestamp(),))}
        candidates = [c for c in candidates if not c.job.recheck or c.job.id not in closed]
    queue = []
    for candidate in candidates:
        job = candidate.job
        age = freshness(job.posting.posted_at, job.first_seen_at, job.posting.source, now, policy.timezone)
        if not fresh_only or age.tier == 0:
            queue.append((age.priority, candidate))
    queue.sort(key=lambda item: (item[0], -item[1].job.id), reverse=True)
    known = []
    seats = len(queue)
    stop_when_full = not (all_eligible or rescore)
    def refresh_verified_pool():
        nonlocal seats, known
        verify_finalists(db_path, policy, rules, now, fresh_only=fresh_only)
        with connect_db(db_path, read_only=True) as conn:
            ranks, cached, _, _ = selection_pool(conn, policy, rules, now)
        seats = len(ranks)
        ages = (row_age(row, now, policy.timezone) for row in cached)
        known = sorted((a.priority for a in ages if not fresh_only or a.tier == 0), reverse=True)[:seats]

    if stop_when_full:
        refresh_verified_pool()
    profile = None
    screened = sum(bool(c.job.review_gaps) for _, c in queue) if seats else 0
    skip_reasons = Counter()
    if screened:
        profile = load_profile(profile_path)
        index = EvidenceIndex(profile.facts)
        ready = []
        for stamp, candidate in queue:
            job = candidate.job
            if job.review_gaps and (reason := _screen_recheck(job, profile, index)):
                skip_reasons[reason] += 1
            else:
                ready.append((stamp, candidate))
        queue = ready
    screening = dict(screened_rechecks=screened, skipped_rechecks=skip_reasons.total(), skip_reasons=dict(skip_reasons))
    queue = queue[:limit]
    if not queue or not seats:
        return TriageRun(0, 0, (), shortlist_full=stop_when_full and len(known) >= seats, **screening)
    settings = _load_settings(config_path, policy.maximum_required_years)
    attempted = 0

    def next_batch(in_flight=0):
        batch = []
        for stamp, candidate in queue[attempted:attempted + settings.parallel_slots - in_flight]:
            # Cached winners of equal or greater recency and every in-flight job can fill a slot.
            if in_flight + len(batch) + sum(date >= stamp for date in known) >= seats:
                break
            batch.append((stamp, candidate))
        return batch

    batch = next_batch()
    if not batch:
        return TriageRun(0, 0, (), shortlist_full=True, **screening)
    profile = profile or load_profile(profile_path)
    needed_tracks = {track for candidate in candidates for track in candidate.tracks}
    rubrics = {
        track.name: _read_rubric(track, db_path.parent)
        for track in policy.tracks
        if track.name in needed_tracks
    }
    progress = Checkpoints(db_path, rescore)
    trace_dir = db_path.parent / "traces"
    trace_dir.mkdir(exist_ok=True)
    trace_path = trace_dir / f"{datetime.now(UTC).date().isoformat()}.jsonl"
    scored = 0
    failed = []
    calls = invalid = 0
    with (
        server(settings) if server else nullcontext(),
        httpx.Client(timeout=120, trust_env=False, follow_redirects=False) as client,
    ):
        model = LocalModel.connect(client, settings.base_url, settings.model)
        with ThreadPoolExecutor(max_workers=settings.parallel_slots) as pool, trace_path.open("a", encoding="utf-8") as trace:
            work = {}
            while batch or work:
                for stamp, candidate in batch:
                    future = pool.submit(_score_job, model, candidate, profile, rubrics, progress)
                    work[future] = stamp, candidate.job
                attempted += len(batch)
                # Refill a free slot immediately, reserving one possible winner
                # for each newer job still running. Never speculate past the cap.
                finished, _ = wait(work, return_when=FIRST_COMPLETED)
                for future in finished:
                    stamp, stored_job = work.pop(future)
                    job_id = stored_job.id
                    score, attempts = future.result()
                    calls += sum(not a.get("cached") for a in attempts)
                    invalid += sum(attempt["invalid_response"] for attempt in attempts)
                    for attempt in attempts:
                        trace.write(json.dumps(attempt, ensure_ascii=False) + "\n")
                    trace.flush()
                    if score is None:
                        last = next(a for a in reversed(attempts) if a.get("error"))
                        if report_deferred and last.get("failure_kind") in {"timeout", "validation", "context", "output_limit"}:
                            report_deferred(job_id, f"{last['stage']} {last['failure_kind']}")
                        else:
                            failed.append((job_id, last["error"]))
                    if report_calls:
                        report_calls(calls, invalid)
                    if score is not None:
                        on_saved = None
                        if stored_job.recheck:
                            score.setdefault("assessment", {})["previous"] = {
                                "fit": stored_job.previous_fit, "work_alignment": stored_job.previous_work,
                            }
                        work_pass = (score["track"] in needed_tracks and
                                     score["work_alignment"] >= work_floor(stored_job.posting))
                        if report_score:
                            on_saved = partial(report_score, stored_job.recheck, work_pass, score["fit"])
                        saved = save_job_score(
                            db_path, job_id, model.model, score, refresh_unshown=rescore or stored_job.recheck,
                            pick_date=pick_date, expected_posting=stored_job.posting, on_saved=on_saved,
                        )
                        scored += saved
                        if saved and stored_job.recheck and report_recheck:
                            report_recheck(job_id, stored_job.previous_fit, score)
                        if stop_when_full and saved and work_pass and score["fit"] >= rules.fit:
                            known = sorted([*known, stamp], reverse=True)[:seats]
                batch = next_batch(len(work))
                if stop_when_full and not batch and not work:
                    refresh_verified_pool()
                    batch = next_batch()
    return TriageRun(attempted, scored, tuple(sorted(failed)), calls, invalid,
                     stop_when_full and len(known) >= seats, **screening)


def _load_settings(config_path: Path, maximum_required_years: float) -> TriageSettings:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    providers = config.get("providers")
    triage = providers.get("triage") if isinstance(providers, dict) else None
    if not isinstance(triage, dict) or triage.get("backend") != "local":
        raise ValueError("Set providers.triage.backend to local.")
    model = triage.get("model")
    base_url = triage.get("base_url")
    slots = triage.get("parallel_slots", 2)
    if not isinstance(base_url, str) or (model is not None and (not isinstance(model, str) or not model.strip())):
        raise ValueError("Configure a local base_url and, optionally, a model name.")
    if type(slots) is not int or not 1 <= slots <= 4:
        raise ValueError("Set providers.triage.parallel_slots to an integer from 1 to 4.")
    return TriageSettings(local_base_url(base_url), model, slots, maximum_required_years)


def _read_rubric(track: TrackRule, data_dir: Path) -> str:
    local = data_dir / track.rubric
    if local.is_file():
        text = local.read_text(encoding="utf-8")[:1000].strip()
        return text + (
            "\nIf this private rubric uses five points, interpret 3 as an acceptable bridge (6/10), "
            "4 as strong (8/10), and 5 as exceptional (10/10). Use intermediate grades where appropriate."
        )
    return (Path("sample_data") / track.rubric).read_text(encoding="utf-8")[:1000].strip()


@dataclass(frozen=True)
class Checkpoints:
    path: Path
    refresh: bool = False

    def read(self, job_id, phase, digest):
        if self.refresh:
            return None
        with connect_db(self.path, read_only=True) as conn:
            row = conn.execute(
                "SELECT result FROM triage_checkpoints WHERE job_id=? AND phase=? AND fingerprint=?",
                (job_id, phase, digest),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def save(self, job_id, phase, digest, result):
        with connect_db(self.path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO triage_checkpoints(job_id,phase,fingerprint,result) VALUES(?,?,?,?)",
                (job_id, phase, digest, json.dumps(result)),
            )


def _score_job(
    model: LocalModel,
    decision: EligibilityDecision,
    profile: CandidateProfile,
    rubrics: dict[str, str],
    progress: Checkpoints | None = None,
) -> tuple[dict | None, list[dict]]:
    """Combine independent assessments only after both finish. Never publish partial scores."""
    posting = decision.job.posting
    job_id = decision.job.id
    plan = Requirements.extract(posting.raw_text)
    attempts = []

    def phase(name, inputs, run):
        fingerprint = sha256(json.dumps([
            SCORE_REVISION, CRITERIA_VERSION, model.model, posting.title, posting.raw_text, posting.location, inputs,
        ], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        result = progress.read(job_id, name, fingerprint) if progress else None
        if result is not None:
            attempts.append(dict(job_id=job_id, model=model.model, stage=name, cached=True,
                                 score_revision=SCORE_REVISION, at=datetime.now(UTC).isoformat(),
                                 error=None, latency_ms=0, invalid_response=False, attempt=0))
            return result
        result, traces = run()
        attempts.extend(traces)
        if result is not None and progress:
            progress.save(job_id, name, fingerprint, result)
        return result

    work = phase("work", [decision.tracks, [rubrics[t] for t in decision.tracks], profile.goals],
                 lambda: _assess_work(model, decision, plan, profile.goals, rubrics))
    if work and work["track"] == "other":
        fit = {"fit": 1, "years_required": None, "evidence": evidence_sentences(plan.duties)[:1], "flags": [],
               "reason": "The primary duties fall outside the selected role tracks."}
    else:
        # Do not keep calling an offline or overloaded server. Local credential checks still run.
        available = work is not None or (
            attempts[-1]["failure_kind"] == "validation" and attempts[-1]["invalid_response"]
        )
        fit = phase("fit", [profile.facts, profile.origins, profile.professional_experience_years],
                    lambda: _assess_fit(model, decision, plan, profile, available))

    if work is None or fit is None:
        error = next(a for a in reversed(attempts) if a["error"])
        error["partial"] = {**(work or {}), **(fit or {})}
        return None, attempts

    checks = fit.pop("checks", [])
    components = fit.pop("components", None)
    return {
        **work, **fit,
        "reason": f"Work: {work['work_reason']} Fit: {fit['reason']}",
        "assessment": {"criteria_version": CRITERIA_VERSION, "work_reason": work["work_reason"], "fit_reason": fit["reason"],
                       "checks": checks, **({"components": components} if components else {})},
    }, attempts


def _assess_work(model, decision, plan, goals, rubrics):
    """The interest evaluator never sees experience, credentials or résumé facts."""
    posting = decision.job.posting
    allowed = (*decision.tracks, "other")
    work_schema = WorkAssessment.model_json_schema()
    work_schema["properties"]["track"] = {"type": "string", "enum": list(allowed)}
    rubrics_text = "\n".join(f"{track}: {rubrics[track]}" for track in decision.tracks)
    work_prompt = (
        "Classify the role and assess its work alignment using its primary day-to-day duties. "
        "DA includes data analysis and business intelligence, DS includes applied data science and operations research, "
        "MLE is machine learning engineering or research, and BIZ includes business operations, corporate strategy, "
        "corporate development and finance. People research with surveys, statistics or R/Python "
        "is outside MLE. Use other when the core work is outside the allowed tracks. Score work alignment "
        "on this 1–10 scale independently of the candidate's qualifications. 1 unrelated; 2 tangential; "
        "3 occasional relevant tasks; 4 mainly routine reporting; 5 some analysis but limited decisions; "
        "6 acceptable quantitative bridge, including typical finance planning; 7 recurring quantitative "
        "decision-making; 8 substantial ownership of preferred work; 9 preferred work is the primary duty; "
        "10 sustained ownership of exactly the preferred problems and methods. Use all ten levels. "
        "Use track rubrics for their descriptions of work. This ten-point scale governs the numbers. "
        "Use null for an unstated work mode. Onsite locations alone don't imply remote. "
        "Score the actual mix of duties. Frequent statistical modeling, causal experimentation, forecasting, "
        "optimization, quantitative finance, applied modeling and evaluation are preferred. "
        "Routine planning, coordination, dashboard upkeep, infrastructure, monitoring and model serving alone "
        "are bridge work. A quantitative title or willingness to take the job earns no bonus. "
        "For reason, copy one short verbatim phrase (at most 12 words) from the duty most relevant to your score.\n"
        f"Allowed tracks: {', '.join(allowed)}\n"
        f"Work alignment rubrics\n{rubrics_text}\n"
        f"Career goals\n{json.dumps(goals, ensure_ascii=False)}\n"
        f"Posting\n{posting.title}\n{posting.location or ''}\n{posting.raw_text}"
    )

    def check_work(work: WorkAssessment) -> None:
        if work.track not in allowed:
            raise ValueError("Completion selected an invalid track.")
        if not work.reason.strip():
            raise ValueError("The work alignment reason must be nonempty.")

    work, attempts = _assess(
        model, decision.job.id, "work", work_prompt, work_schema, WorkAssessment, check_work, max_tokens=192,
    )
    if work is None:
        return None, attempts

    duties = plan.duties
    work_cap = work_ceiling(duties)
    if work.track == "mle" and "ds" in allowed and operations_research_title(posting.title):
        work.track = "ds"
    if work.track == "mle" and re.search(r"employee (?:engagement|development|retention)|manager effectiveness|organizational psychology",
                                         posting.title + " " + duties, re.I) and not re.search(
            r"machine learning|train(?:ing)? models|ML (?:models|systems)", duties, re.I):
        work.track = next((t for t in ("ds", "da") if t in allowed), "other")
    excerpt = work_excerpt(plan, goals)
    quote = work.reason.strip(" “”\"")
    if 4 <= len(quote.split()) <= 12 and quote in duties:
        excerpt = quote
    return {
        "track": work.track, "work_alignment": min(work.work_alignment, work_cap),
        "work_mode": work.work_mode,
        "work_reason": excerpt or "No specific duty identified in this posting.",
    }, attempts


def _ordinary_duty(line, gap, required):
    """Only a secondary duty can be compensated for by other verified work."""
    return (line not in required and gap not in {"credential", "tenure", "ownership"}
            and not experience_requirement(line) and not method_gap(line, "")
            and not (gap == "tool" and _named_skill_gap(line, ""))
            and not re.search(r"\b(?:must|mandatory|required|essential|expertise|own(?:ership)?|"
                              r"lead|production|on.call|deployment|distributed|infrastructure|"
                              r"model serving|reinforcement learning|fine.tun\w*|clearance|certification)\b", line, re.I))


def _plausible(line, keys, coverage, profile):
    proof = [(profile.facts[k], profile.origins.get(k, "")) for k in keys]
    return (bool(proof) and coverage.covers_tools(line, keys)
            and not _scope_gap(line, *proof[0], proof[1:])
            and not _named_skill_gap(line, " ".join(fact for fact, _ in proof)))


def _propose(line, gap, cited, coverage, profile, retrieval):
    if gap in {"credential", "tenure", "ownership"} or experience_requirement(line):
        return []
    keys = coverage.propose(line, cited, retrieval, profile.facts)
    return keys if _plausible(line, keys, coverage, profile) else []


def _review_barrier(plan, coverage, unresolved):
    """One ordinary duty may remain only if two other checks could corroborate the work."""
    if not unresolved:
        return None
    if len(unresolved) > 1:
        return "multiple unsupported checks"
    n, gap = unresolved[0]
    line = plan.choices[n]
    if not _ordinary_duty(line, gap, plan.required):
        return "required gap" if line in plan.required else "specialized duty"
    if len(plan.choices) < 3 or coverage.matched < 2:
        return "too little other evidence"
    return None


@dataclass(frozen=True)
class ReviewPlan:
    proposals: dict[int, list[str]] = field(default_factory=dict)
    search: tuple[int, ...] = ()
    barrier: str | None = None


def _review_plan(plan, coverage, profile, retrieval, disputed, initial):
    """Use the same evidence rules before queueing a recheck and after the first model pass."""
    if len(disputed) > 2:
        return ReviewPlan(barrier="too many disputes")
    if initial < 5 and len(plan.choices) > 1:
        return ReviewPlan(barrier="too little other evidence")
    proposals, unresolved = {}, []
    for n, gap, cited in disputed:
        keys = _propose(plan.choices[n], gap, cited, coverage, profile, retrieval[n])
        if keys:
            proposals[n] = keys
        else:
            unresolved.append((n, gap))
    barrier = _review_barrier(plan, coverage, unresolved)
    if initial < 6:
        # First-pass arithmetic gives a 5 for two disputed checks out of three.
        # Require a proposal for each and at least two distinct documented skills.
        proof = [{"requirement": plan.choices[n], "ids": keys} for n, keys in proposals.items()]
        if unresolved or coverage.corroborated(proof) < 2:
            barrier = barrier or "too little corroboration"
    if not barrier:
        return ReviewPlan(proposals)
    # Strong coverage can justify looking for differently phrased evidence.
    # It cannot itself change a verdict or establish duration and ownership.
    if unresolved and initial >= 5 and coverage.matched >= 2 and (coverage.score or 0) >= 7.5:
        keys = [k for k, credit in coverage.credit.items() if credit > .65]
        if all(gap in {"method", "scope", "other"} and not experience_requirement(plan.choices[n])
               and _plausible(plan.choices[n], keys, coverage, profile) for n, gap in unresolved):
            return ReviewPlan(proposals, tuple(n for n, _ in unresolved))
    return ReviewPlan(barrier=barrier)


def _screen_recheck(item, profile, index):
    """Return a fixed skip category without loading the model or quoting private facts."""
    plan = Requirements.extract(item.posting.raw_text)
    numbers = {line: n for n, line in plan.choices.items()}
    if any(line not in numbers for line, _ in item.review_gaps):
        return "criteria changed"
    disputed = [(numbers[line], gap_category(gap, line), ()) for line, gap in item.review_gaps]
    credential, specialist, experience, known, ownership = _constraints(item.posting, plan, profile)
    minimum = experience[0] if experience else None
    if credential or specialist or ownership or (minimum is not None and minimum > known):
        return "fixed qualification limit"
    coverage = classical_fit(plan, profile.facts, profile.origins, known, minimum)
    retrieval = {n: index.retrieve(plan.choices[n]) for n, _, _ in disputed}
    return _review_plan(plan, coverage, profile, retrieval, disputed, item.previous_fit).barrier


def _find_facts(model, job_id, disputed, choices, profile, coverage):
    """Search only for proof of the disputed tasks, without showing scores or earlier judgments."""
    facts = {k: [profile.origins.get(k, "Resume"), text] for k, text in profile.facts.items()
             if coverage.credit[k] > .65}
    prompt = (
        "Find resume facts that demonstrate each task, including equivalent work in another field. "
        "Return one list of zero to three distinct IDs per task, in order. Return [] for a task "
        "with no relevant accomplishment. Shared words alone are insufficient. Never invent experience.\n"
        f"Tasks\n{json.dumps([choices[n] for n in disputed], ensure_ascii=False)}\n"
        f"Resume facts by ID\n{json.dumps(facts, ensure_ascii=False)}"
    )
    schema = FactSearch.model_json_schema()
    schema["properties"]["matches"].update(minItems=len(disputed), maxItems=len(disputed),
        items={"type": "array", "maxItems": 3, "items": {"type": "string", "enum": list(facts)}})

    def validate(result):
        if len(result.matches) != len(disputed) or any(
            len(keys) > 3 or len(set(keys)) != len(keys) or set(keys) - facts.keys() for keys in result.matches
        ):
            raise ValueError("Use one list of zero to three distinct supplied fact IDs for each task.")

    result, attempts = _assess(model, job_id, "fact_search", prompt, schema, FactSearch, validate, max_tokens=192)
    for attempt in attempts:
        attempt["criteria"] = list(disputed)
    if result is None:
        return None, attempts
    return {n: keys for n, keys in zip(disputed, result.matches, strict=True)
            if _plausible(choices[n], keys, coverage, profile)}, attempts


@dataclass(frozen=True)
class Verification:
    ratings: dict[int, str]
    uncovered: str | None
    absent_scope: set[str]
    reconsidered_from: int | None
    searched: bool


def _verify_checks(model, decision, plan, profile, review, coverage, retrieval, hard_limit):
    """Validate every claimed match, including alternate evidence for a disputed check."""
    choices = plan.choices
    attempts = []
    scope_gaps = {}
    for check in review.checks:
        cited = [k for k in [check.resume_id, *check.supporting_ids] if k]
        requirement = choices[check.requirement]
        check.material_gap = gap_category(check.material_gap, requirement)
        if cited and not check.material_gap:
            primary, *extra = [(profile.facts[key], profile.origins.get(key, "")) for key in cited]
            gap = _scope_gap(requirement, *primary, extra)
            if (not gap and _named_skill_gap(requirement, " ".join(profile.facts[k] for k in cited))
                    and coverage.propose(requirement, cited, retrieval[check.requirement], profile.facts)):
                gap = "tool"
            if gap:
                check.material_gap = gap
                scope_gaps[check.requirement] = set()
                if re.search(r"monitor|troubleshoot|maintain|on.call|reliability", requirement, re.I):
                    scope_gaps[check.requirement].add("operations")
                if re.search(r"deploy|serving|inferen|operationaliz", requirement, re.I):
                    scope_gaps[check.requirement].add("deployment")
    initial = _grounded_qualifications(review, choices, 0)["fit"]
    disputed = [(c.requirement, c.material_gap, [c.resume_id, *c.supporting_ids])
                for c in review.checks if c.material_gap]
    review_plan = (ReviewPlan(barrier="qualification limit") if hard_limit else
                   _review_plan(plan, coverage, profile, retrieval, disputed, initial))
    replacements = dict(review_plan.proposals)
    if review_plan.search:
        found, history = _find_facts(model, decision.job.id, review_plan.search, choices, profile, coverage)
        attempts.extend(history)
        if found is None:
            return None, attempts
        replacements.update(found)
    numbers = {c.requirement: c for c in review.checks}
    proposed = {n: numbers[n].model_copy(update={"resume_id": keys[0], "supporting_ids": keys[1:]})
                for n, keys in replacements.items()}

    # Keep the initial gap until both reviewers accept replacement evidence.
    # An unsupported duty stays in the denominator even when there is no pair to review.
    duties_text = json.dumps(list(choices.values()), ensure_ascii=False)
    verified = {}
    uncovered_gap = None
    reconsidered = False
    for stage, context in (("evidence", ""), ("scope", f"Role: {decision.job.posting.title}\nDuties: {duties_text}\n")):
        unresolved = [(c.requirement, c.material_gap) for c in review.checks
                      if c.material_gap and c.requirement not in proposed]
        if review_plan.barrier or (initial < 6 and unresolved) or _review_barrier(plan, coverage, unresolved):
            break
        reconsidered = bool(disputed)
        pairs = [proposed.get(c.requirement, c) for c in review.checks if c.resume_id or c.requirement in proposed]
        evidence_review, evidence_attempts = _review_evidence(
            model, decision.job.id, stage, context, pairs, choices, profile.facts, profile.origins,
            plan.remaining if stage == "scope" else [],
        )
        for attempt in evidence_attempts:
            attempt["criteria"] = [c.requirement for c in pairs]
            if proposed:
                attempt["alternative_ids"] = {n: pair.resume_id for n, pair in proposed.items()}
                attempt["reviewed_ids"] = {n: [pair.resume_id, *pair.supporting_ids] for n, pair in proposed.items()}
        attempts.extend(evidence_attempts)
        if evidence_review is None:
            return None, attempts
        if stage == "scope" and evidence_review.uncovered_requirement:
            uncovered_gap = evidence_review.uncovered_requirement
        for pair, verdict in zip(pairs, evidence_review.verdicts, strict=True):
            check = numbers[pair.requirement]
            if verdict.support in ("missing", "partial"):
                check.material_gap = check.material_gap or ("scope" if stage == "scope" else "other")
                proposed.pop(pair.requirement, None)
                if verdict.support == "missing":
                    check.resume_id = None
                    check.supporting_ids = []
                elif pair is not check:
                    check.resume_id, check.supporting_ids = pair.resume_id, pair.supporting_ids
            elif stage == "scope":
                if pair.requirement in proposed:
                    check.resume_id, check.supporting_ids = pair.resume_id, pair.supporting_ids
                    check.material_gap = None
                if check.material_gap:
                    continue
                verified[check.requirement] = verdict.support

    for check in review.checks:
        if check.resume_id and not check.material_gap:
            proof = " ".join(profile.facts[k] for k in [check.resume_id, *check.supporting_ids])
            if _named_skill_gap(choices[check.requirement], proof):
                check.material_gap = "tool"
                verified.pop(check.requirement, None)
    absent_scope = {gap for n, issues in scope_gaps.items() if n not in verified for gap in issues}
    return Verification(verified, uncovered_gap, absent_scope, initial if reconsidered else None,
                        bool(review_plan.search)), attempts


def _constraints(posting, plan, profile):
    """Apply the same degree path, duration and ownership rules to cached and fresh work."""
    degree = documented_degree(profile.facts.values())
    citations = [(fact, profile.origins.get(key, "")) for key, fact in profile.facts.items()]
    requirements = list(experience_requirements(posting.raw_text, degree=degree))
    experience = max(requirements, key=lambda item: item[0], default=None)
    specialist = [(gap, line) for n, line in requirements if (gap := specialist_gap(n, line, citations))]
    credential = credential_gap(plan.required, profile.facts.values(), degree)
    years = profile.professional_experience_years
    known = documented_years(citations) if years is None else years
    ownership = missing_ownership([*plan.required, *plan.duties.splitlines()], citations)
    return credential, specialist, experience, known, ownership


def _assess_fit(model, decision, plan, profile, available=True):
    """Check a fixed set of job requirements without seeing the work score or personal goals."""
    posting = decision.job.posting
    required = plan.required
    attempts = []
    credential, specialist, experience, known, ownership = _constraints(posting, plan, profile)
    minimum = experience[0] if experience else None
    # Eligibility uses the least restrictive offered path. Fit uses the candidate's degree path.
    advertised = experience_requirement(posting.raw_text)
    stored = {
        "years_required": advertised[0] if advertised else None, "flags": [],
    }
    if credential:
        gaps = [credential, *specialist]
        return {
            **stored, "fit": 3, "evidence": list(dict.fromkeys(line for _, line in gaps)),
            "flags": [gap for gap, _ in gaps],
            "reason": " ".join(gap for gap, _ in gaps),
            "components": {"decision": "limited", "limits": ["credential"]},
            "checks": [{"requirement": line, "type": "required", "support": "missing",
                        "ids": [], "retrieved": [], "gap": "credential" if i == 0 else "tenure"}
                       for i, (_, line) in enumerate(gaps)],
        }, attempts
    choices, uncovered = plan.choices, plan.remaining
    criteria = list(choices.values())
    if not criteria:
        return {**stored, "fit": 4, "reason": "Insufficient substantive requirements to establish a competitive fit.",
                "evidence": [], "flags": ["insufficient_requirements"]}, attempts
    if not available:
        return None, attempts
    count = len(choices)
    years = profile.professional_experience_years
    coverage = classical_fit(plan, profile.facts, profile.origins, known, minimum)
    experience_gap = minimum is not None and minimum > known
    index = EvidenceIndex(profile.facts)
    retrieval = {n: index.retrieve(line) for n, line in choices.items()}
    hints = {n: list(scores)[:3] for n, scores in retrieval.items()}
    ranked = dict.fromkeys(key for rank in range(3) for keys in hints.values() for key in keys[rank:rank+1])
    facts = {key: profile.facts[key] for key in [*ranked, *profile.facts]}
    prompt = (
        f"Assess all {count} numbered criteria once each against the full resume. "
        "Check every material part, ownership, required field and professional depth. Preferences are optional. "
        "Only assess the candidate's duties. Receiving coaching or another team's work does not establish an ownership requirement. "
        "Interview steps, employer screening and source credits are not resume requirements. "
        "Check all allowed alternatives before marking a gap. Credentials are degrees, licenses or certifications. "
        "Software platforms are tools. Defining metrics need not mean operating a metrics system. "
        "Choose resume_id for the most relevant accomplishment and up to two distinct supporting_ids for other parts. "
        "If supported, set material_gap to null. Otherwise choose the single most important missing element: "
        "credential, tenure, method, tool, scope, ownership or other. Use a null resume_id and [] if no evidence. "
        "Never leave both resume_id and material_gap null. Do not infer autonomy, duration or leadership from the job text. "
        "Methods and outcomes transfer across industries. A tool alone does not prove a task. "
        "One accomplishment or project cannot establish professional tenure. "
        f"Professional years across fields: {years if years is not None else 'unknown'}. "
        f"Applicable minimum: {minimum if minimum is not None else 'unstated'}. "
        "Retrieval suggestions are unverified. Use any supplied ID or decline all.\n"
        f"Suggested IDs by criterion\n{json.dumps(hints)}\n"
        f"Job criteria by number\n{json.dumps(choices, ensure_ascii=False)}\n"
        f"Resume facts by ID\n{json.dumps(facts, ensure_ascii=False)}\n"
        f"Resume provenance and role metadata (unmarked entries have unknown provenance)\n{json.dumps(profile.origins, ensure_ascii=False)}\n"
        "General professional tenure is not specialist DS or ML tenure. A prototype, accuracy metric or API does "
        "not by itself prove production deployment, maintenance, enterprise scale or professional leadership.\n"
        f"Complete posting\n{posting.title}\n{posting.raw_text}"
    )

    def check_qualifications(review: QualificationAssessment) -> None:
        codes = {check.requirement for check in review.checks}
        if len(review.checks) != count or len(codes) != count or not codes <= choices.keys():
            raise ValueError("Assess distinct required criteria using their supplied numbers.")
        for check in review.checks:
            if check.resume_id is not None and check.resume_id not in profile.facts:
                raise ValueError("Cite a supplied resume ID for each documented qualification.")
            if (any(key not in profile.facts for key in check.supporting_ids) or check.resume_id in check.supporting_ids
                    or len(set(check.supporting_ids)) != len(check.supporting_ids) or check.supporting_ids and not check.resume_id):
                raise ValueError("Additional proof must cite distinct supplied resume facts alongside a primary fact.")
            if check.material_gap is None and check.resume_id is None:
                raise ValueError("Choose a material gap category for a requirement without resume evidence.")

    review, review_attempts = _assess(
        model, decision.job.id, "qualifications", prompt, _qualification_schema(choices, facts, count),
        QualificationAssessment, check_qualifications, max_tokens=max(544, 96 * count + 128),
    )
    for attempt in review_attempts:
        attempt["requirements"] = choices
        attempt["retrieval"] = hints
        attempt["remaining_criteria"] = uncovered
    attempts.extend(review_attempts)
    if review is None:
        return None, attempts

    hard_limit = bool(experience_gap or specialist or ownership)
    verification, traces = _verify_checks(model, decision, plan, profile, review, coverage, retrieval, hard_limit)
    attempts.extend(traces)
    if verification is None:
        return None, attempts
    verified = verification.ratings
    uncovered_gap, absent_scope = verification.uncovered, verification.absent_scope
    exceeds = sum(rating == "exceeds" for rating in verified.values())
    grounded = _grounded_qualifications(review, choices, exceeds)
    if absent_scope == {"operations", "deployment"}:
        grounded["fit"] = min(5, grounded["fit"])
    if uncovered_gap:
        grounded.update(fit=min(7, grounded["fit"]), reason="Coverage gap: " + shorten(uncovered_gap, width=160))
        grounded["flags"].append(uncovered_gap)
    gaps = []
    if experience_gap:
        cap = 7 if years is None else max(4, 8 - ceil(minimum - years))
        grounded["fit"] = min(grounded["fit"], cap)
        documented = "Total tenure unverified." if years is None else f"Profile lists {years:g} year{'s' if years != 1 else ''} in total."
        gaps.append((f"This path requires at least {minimum:g} years. {documented}", experience[1]))
    if specialist:
        grounded["fit"] = min(grounded["fit"], 6)
        gaps.extend(specialist)
    if ownership:
        grounded["fit"] = min(grounded["fit"], 6 if experience_gap or len(ownership) > 1 else 7)
        gaps.extend((f"Undocumented scope ({label}).", line) for label, line in ownership.items())
    if gaps:
        grounded["reason"] = " ".join(gap for gap, _ in gaps)
        grounded["flags"].extend(gap for gap, _ in gaps)
        grounded["evidence"] = list(dict.fromkeys([line for _, line in gaps] + grounded["evidence"]))[:6]
    records, pairs = [], []
    blockers = {line: "ownership" for line in ownership.values()}
    blockers.update({line: "tenure" for _, line in specialist})
    if experience_gap:
        blockers[experience[1]] = "tenure"
    if uncovered_gap:
        blockers.setdefault(uncovered_gap, "scope")
    for check in review.checks:
        n = check.requirement
        line = choices[n]
        ids = [key for key in [check.resume_id, *check.supporting_ids] if key] if check.resume_id else []
        gap = blockers.get(line, check.material_gap)
        status = "missing" if not ids else "partial" if gap else verified.get(n, "unverified")
        records.append({"requirement": line, "type": "required" if line in required else "duty",
                        "support": status, "ids": ids, "retrieved": hints[n]})
        if gap:
            records[-1]["gap"] = gap
        if gap or experience_requirement(line):
            continue
        for key in ids:
            origin = profile.origins.get(key, "Resume")
            rank = relevance(line, profile.facts[key], origin)
            match = retrieval[n].get(key, 0)
            skills = len(coverage.cited_skills(line, key))
            if rank[0] or match or skills:
                pairs.append(((skills, rank[0], match, *rank[1:]), n, key))
    records.extend({"requirement": line, "type": "required" if line in required else "duty",
                    "support": "missing", "ids": [], "retrieved": [], "gap": category}
                   for line, category in blockers.items() if line not in criteria)
    grounded["checks"] = records
    baseline = grounded["fit"]
    limits = {label for label, applies in (
        ("total tenure", experience_gap), ("specialist tenure", specialist), ("ownership", ownership),
        ("uncovered requirement", uncovered_gap), ("operating scope", absent_scope),
    ) if applies}
    for check in review.checks:
        line = choices[check.requirement]
        if check.material_gap and line not in blockers and not _ordinary_duty(line, check.material_gap, required):
            category = "required" if line in required else "duty"
            limits.add(f"{category} {check.material_gap}")
    grounded["fit"], components = hybrid_fit(coverage, records, baseline, limited=bool(limits))
    grounded["components"] = {**components, "limits": sorted(limits),
                              "fact_search": verification.searched,
                              "second_look": verification.reconsidered_from is not None,
                              "initial_fit": verification.reconsidered_from or baseline}
    if grounded["fit"] < 8 <= baseline:
        grounded["reason"] = f"Documented skill coverage is low ({coverage.matched}/{coverage.total})."
    caveat = next((c for c in records if c.get("gap")), None)
    if grounded["fit"] >= 8 and caveat:
        qualifier = "Partial" if caveat["support"] == "partial" else "Unproven"
        grounded["reason"] = f"{qualifier} duty · {shorten(caveat['requirement'], width=92, placeholder='…')}"
        grounded["evidence"] = list(dict.fromkeys([caveat["requirement"], *grounded["evidence"]]))[:6]
    if pairs and (grounded["fit"] >= 8 or gaps):
        _, n, key = max(pairs, key=lambda pair: pair[0])
        origin = profile.origins.get(key, "Resume")
        fact = fact_excerpt(profile.facts[key], choices[n])
        if grounded["fit"] >= 8:
            criterion = shorten(choices[n], width=105, placeholder="…")
            if caveat:
                grounded["reason"] += f" Related · {origin}: {fact}"
                grounded["evidence"] = grounded["evidence"][:1] + list(dict.fromkeys(
                    [choices[n], *grounded["evidence"][1:]]))[:5]
            else:
                grounded["reason"] = f"{origin}: {fact} Requirement: {criterion}"
                grounded["evidence"] = list(dict.fromkeys([choices[n], *grounded["evidence"]]))
        else:
            grounded["reason"] += f" Related · {origin}: {fact}"
        review_attempts[-1]["displayed_evidence"] = {"requirement": n, "resume_id": key}
    return {**stored, **grounded}, attempts


def _scope_gap(requirement, fact, origin, extra=()):
    citations = [(fact, origin), *extra]
    fact = " ".join(f for f, _ in citations)
    production = re.compile(r"\b(?:production|enterprise.scale|operationaliz\w*|at scale|scalable (?:model )?(?:serving|inference)|on.call)\b", re.I)
    operations = re.compile(r"\b(?:deploy\w*|inferenc\w*|serving|monitor\w*|maintain\w*|reliabil\w*|operationaliz\w*|scale[ds]?|operat(?:ed|ing)|on.call)\b", re.I)
    operating_system = re.search(r"model serving|deployed models|inference infrastructure|ML infrastructure|"
                                 r"infrastructure.{0,50}(?:monitor|reliability|scale)", requirement, re.I)
    if (production.search(requirement) or operating_system) and operations.search(requirement) and not re.search(r"\bor equivalent\b", requirement, re.I):
        def operated_live_system(text):
            if re.search(r"\b(?:no|never|not|without)\b.{0,30}\b(?:deployed|production|operated|maintained)\b", text, re.I):
                return False
            documented = production.search(text) or re.search(r"\b(?:customers|live traffic|active users|on.call)\b", text, re.I)
            if operating_system and not production.search(requirement):
                documented = documented or re.search(r"infrastructure|deployed models|serving systems?", text, re.I)
            return documented and operations.search(text)

        # A deployment in one project and production data in another do not
        # establish production deployment.
        if not any(operated_live_system(text) for text, _ in citations):
            return "scope"
    if re.search(r"\b(?:reinforcement learning|RL) environments?\b", requirement, re.I) and not re.search(
            r"reinforcement learning|\bRL\b|reward function|policy gradient", fact, re.I):
        return "method"
    minimum = experience_requirement(requirement)
    if minimum and specialist_gap(*minimum, citations):
        return "tenure"
    return "method" if method_gap(requirement, fact) else None


def _review_evidence(
    model: LocalModel,
    job_id: int,
    stage: str,
    context: str,
    checks: list[RequirementAssessment],
    criteria: dict[int, str],
    facts: dict[str, str],
    origins: dict[str, str],
    remaining: list[str],
) -> tuple[EvidenceReview | ScopeReview | None, list[dict]]:
    pairs = [
        {"requirement": criteria[check.requirement], "resume": facts[check.resume_id], "provenance": origins.get(check.resume_id, "Resume"),
         "additional": [{"text": facts[k], "provenance": origins.get(k, "Resume")} for k in check.supporting_ids]}
        for check in checks
    ]
    review_type = ScopeReview if context else EvidenceReview
    schema = review_type.model_json_schema()
    schema["properties"]["verdicts"].update(minItems=len(pairs), maxItems=len(pairs))
    scope_prompt = (
        "Interpret broad terms such as technical ownership in the context of this role's actual work. "
        "A finance forecast demonstrates financial analysis. Evidence of ownership for an engineering role "
        "must describe engineering work, such as designing, testing and delivering a software system. "
    ) if context else ""
    scope_rule = "A combined requirement needs evidence of each essential part. " if context else ""
    rating = (
        "Rate each exact resume quote: missing for unrelated work, partial for some relevant work with a material gap, "
        "meets for demonstrated ability at plausible scope, exceeds for specific evidence of the same work at "
        "clearly greater scope than required. An impressive number or an unrelated accomplishment does not establish "
        "greater scope. When the job leaves scope vague, use meets for a supported match. "
    ) if context else "Set supported to true when the exact resume quote shows the required ability at plausible scope. "
    coverage = ""
    if context and remaining:
        schema.setdefault("required", []).append("uncovered_requirement")
        coverage = ("Check the remaining statements for any distinct essential obligation still unsupported by "
                    "the supplied evidence. Set uncovered_requirement to that exact listed statement, otherwise null. "
                    "Optional preferences alone are not gaps. Remaining statements: " + json.dumps(remaining)
                    + "\nFull resume facts and provenance for coverage: " + json.dumps(
                        {key: [origins.get(key), text] for key, text in facts.items()}, ensure_ascii=False) + "\n")
    prompt = (
        "Return a separate evidence verdict for every pair, in the order shown. "
        f"{rating}"
        "Read the primary and additional facts together. Different accomplishments can demonstrate different "
        "skills. Do not transfer duration, ownership, scale or production use from one project to another. "
        f"{scope_prompt}State the specific overlapping work or the important gap in at most 18 words per verdict. "
        f"A shared tool, verb or broad subject alone is partial. {scope_rule}"
        "When a requirement specifies both an ability and a tool, citing the tool alone leaves the ability unproven. "
        "When it lists alternatives with 'or', evidence of one alternative can suffice. Respect the stated scope. "
        "Independent work is valid when it demonstrates the actual skill at comparable scope. "
        "Equivalent work in other domains counts. 'Helped the team by writing the migration' establishes that "
        "the person wrote the migration. Writing SQL reports only partially supports designing databases with SQL. "
        "Use only the proof shown in each pair.\n"
        f"{coverage}{context}Requirement and evidence pairs\n{json.dumps(pairs, ensure_ascii=False)}"
    )

    def check_evidence(result: EvidenceReview | ScopeReview) -> None:
        if isinstance(result, ScopeReview) and remaining and "uncovered_requirement" not in result.model_fields_set:
            raise ValueError("Explicitly assess remaining material requirements.")
        if isinstance(result, ScopeReview) and result.uncovered_requirement is not None and result.uncovered_requirement not in remaining:
            raise ValueError("Identify the unassessed requirement using its exact wording.")
        if len(result.verdicts) != len(pairs) or any(not verdict.reason.strip() for verdict in result.verdicts):
            raise ValueError("Return one verdict with a reason for each supplied evidence pair.")

    return _assess(model, job_id, stage, prompt, schema, review_type, check_evidence, max_tokens=max(384, 76 * len(pairs) + 128))


def _assess[Assessment: BaseModel](
    model: LocalModel,
    job_id: int,
    stage: str,
    prompt: str,
    schema: dict,
    output_type: type[Assessment],
    check: Callable[[Assessment], None],
    *,
    max_tokens: int,
) -> tuple[Assessment | None, list[dict]]:
    attempts = []
    request = prompt
    for attempt in range(1, 3):
        started = monotonic()
        output = None
        assessment = None
        error = None
        failure_kind = None
        invalid_response = False
        metrics = {"max_tokens": max_tokens}
        try:
            kwargs = {"metrics": metrics} if isinstance(model, LocalModel) else {}
            output = model.complete(request, schema, max_tokens=max_tokens, **kwargs)
            parsed = output_type.model_validate_json(output)
            check(parsed)
            assessment = parsed
        except ValidationError as problem:
            invalid = problem.errors(include_input=False, include_context=False, include_url=False)[0]
            fields = ".".join(str(k) for k in invalid["loc"] if isinstance(k, int) or k in
                              {"track", "work_mode", "reason", "work_alignment", "checks", "requirement",
                               "resume_id", "material_gap", "supporting_ids", "verdicts", "support", "supported"})
            error = f"Completion did not match the triage schema ({fields or 'response'}, {invalid['type']})."
            failure_kind = "validation"
            invalid_response = True
        except ValueError as problem:
            failure_kind = "validation"
            error = str(problem)
        except OutputLimit as problem:
            error = str(problem)
            failure_kind = "output_limit"
        except CompletionTimeout as problem:
            failure_kind = "timeout"
            error = str(problem)
        except ContextLimit as problem:
            failure_kind = "context"
            error = str(problem)
        except LocalModelError as problem:
            failure_kind = "server"
            error = str(problem)
        attempts.append({
            **metrics, "job_id": job_id, "score_revision": SCORE_REVISION, "at": datetime.now(UTC).isoformat(),
            "model": model.model,
            "stage": stage,
            "attempt": attempt,
            "prompt_hash": sha256(request.encode()).hexdigest(),
            "latency_ms": round((monotonic() - started) * 1000),
            "output": output,
            "error": error,
            "failure_kind": failure_kind,
            "invalid_response": invalid_response,
        })
        if assessment is not None:
            return assessment, attempts
        if failure_kind in {"timeout", "context", "output_limit"}:
            break
        if failure_kind == "validation":
            request = f"Correct the previous assessment. {error} Return valid JSON.\n{prompt}"
    return None, attempts


def _qualification_schema(choices: dict[int, str], profile: dict[str, str], count: int) -> dict:
    schema = QualificationAssessment.model_json_schema()
    assessment = schema["$defs"]["RequirementAssessment"]
    assessment["properties"]["requirement"] = {"type": "integer", "enum": list(choices)}
    assessment["properties"]["resume_id"] = {
        "anyOf": [{"type": "string", "enum": list(profile)}, {"type": "null"}],
    }
    assessment["properties"]["supporting_ids"]["items"] = {"type": "string", "enum": list(profile)}
    schema["properties"]["checks"].update(minItems=count, maxItems=count)
    return schema


def _grounded_qualifications(
    review: QualificationAssessment, choices: dict[int, str], exceeds: int,
) -> dict:
    gaps = [check for check in review.checks if check.material_gap is not None]
    if gaps:
        supported = len(review.checks) - len(gaps)
        partial = sum(check.resume_id is not None for check in gaps)
        if supported == 0:
            if partial == 0:
                fit = 2
            elif partial == len(gaps):
                fit = 4
            else:
                fit = 3
        elif supported < len(gaps):
            fit = 5
        else:
            # One partial requirement can be a near match when another verified example exceeds the role's scope.
            fit = 7 if len(gaps) == partial == 1 and exceeds > 0 else 6
        check = gaps[0]
        label = "Evidence incomplete" if check.resume_id is None else "Partial evidence"
        role_evidence = choices[check.requirement]
        reason = f"{label} for “{shorten(role_evidence, width=115, placeholder='…')}”."
    else:
        fit = 8 + min(exceeds, 2)
        reason = f"All {len(review.checks)} qualification checks passed." if len(review.checks) > 1 else "The qualification check passed."
    return {
        "fit": fit,
        "reason": reason,
        "evidence": [choices[check.requirement] for check in review.checks],
        "flags": [choices[check.requirement] for check in gaps],
    }
