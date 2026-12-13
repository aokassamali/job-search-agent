from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
import json
import re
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
    qualification_inputs, material_criteria, work_ceiling,
    role_description,
)
from jobagent.pipeline.filters import (
    EligibilityDecision, TrackRule, filter_database, load_filter_policy,
)
from jobagent.pipeline.qualifications import (
    credential_gap, documented_degree, documented_years, method_gap, missing_ownership, relevance, specialist_gap,
)
from jobagent.pipeline.selection import posting_recency, selection_pool, selection_rules, verify_finalists
from jobagent.providers.local import CompletionTimeout, ContextLimit, LocalModel, LocalModelError, local_base_url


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
    material_gap: str | None = Field(min_length=1, max_length=180)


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
    skip_ids: Collection[int] = (),
    report_deferred: Callable[[int, str], None] | None = None,
) -> TriageRun:
    policy = load_filter_policy(config_path)
    now = now or datetime.now(UTC)
    pick_date = policy.pick_date(now)
    candidates = [
        candidate for candidate in filter_database(db_path, policy, now=now, include_scored=rescore)
        if candidate.eligible and candidate.job.id not in skip_ids
    ]
    rules = selection_rules(config_path)
    queue = sorted(((posting_recency(c.job.posting.posted_at, c.job.first_seen_at), c) for c in candidates),
                   key=lambda item: (-item[0], item[1].job.id))[:limit]
    known = []
    seats = len(queue)
    stop_when_full = not (all_eligible or rescore)
    def refresh_verified_pool():
        nonlocal seats, known
        verify_finalists(db_path, policy, rules, now)
        with connect_db(db_path, read_only=True) as conn:
            ranks, cached, _, _ = selection_pool(conn, policy, rules, now)
        seats = len(ranks)
        known = sorted((posting_recency(row["posted_at"], row["first_seen_at"]) for row in cached), reverse=True)[:seats]

    if stop_when_full:
        refresh_verified_pool()
    if not queue or not seats:
        return TriageRun(0, 0, (), shortlist_full=stop_when_full and len(known) >= seats)
    settings = _load_settings(config_path, policy.maximum_required_years)
    attempted = 0

    def next_batch():
        batch = []
        for stamp, candidate in queue[attempted:attempted + settings.parallel_slots]:
            # Cached winners of equal or greater recency and every in-flight job can fill a slot.
            if len(batch) + sum(date >= stamp for date in known) >= seats:
                break
            batch.append((stamp, candidate))
        return batch

    batch = next_batch()
    if not batch:
        return TriageRun(0, 0, (), shortlist_full=True)
    profile = load_profile(profile_path)
    needed_tracks = {track for candidate in candidates for track in candidate.tracks}
    rubrics = {
        track.name: _read_rubric(track, db_path.parent)
        for track in policy.tracks
        if track.name in needed_tracks
    }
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
            while batch:
                work = {pool.submit(_score_job, model, candidate, profile, rubrics): (stamp, candidate.job)
                        for stamp, candidate in batch}
                attempted += len(batch)
                for future in as_completed(work):
                    stamp, stored_job = work[future]
                    job_id = stored_job.id
                    score, attempts = future.result()
                    calls += len(attempts)
                    invalid += sum(attempt["invalid_response"] for attempt in attempts)
                    for attempt in attempts:
                        trace.write(json.dumps(attempt, ensure_ascii=False) + "\n")
                    trace.flush()
                    if score is None:
                        last = attempts[-1]
                        if report_deferred and last.get("failure_kind") in {"timeout", "validation", "context"}:
                            report_deferred(job_id, f"{last['stage']} {last['failure_kind']}")
                        else:
                            failed.append((job_id, last["error"]))
                    if report_calls:
                        report_calls(calls, invalid)
                    if score is not None:
                        saved = save_job_score(
                            db_path, job_id, model.model, score, refresh_unshown=rescore, pick_date=pick_date, expected_posting=stored_job.posting,
                        )
                        scored += saved
                        if (stop_when_full and saved and score["track"] in needed_tracks
                                and score["fit"] >= rules.fit and score["work_alignment"] >= rules.alignment):
                            known = sorted([*known, stamp], reverse=True)[:seats]
                batch = next_batch()
                if stop_when_full and not batch:
                    refresh_verified_pool()
                    batch = next_batch()
    return TriageRun(attempted, scored, tuple(sorted(failed)), calls, invalid, stop_when_full and len(known) >= seats)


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


def _score_job(
    model: LocalModel,
    decision: EligibilityDecision,
    profile: CandidateProfile,
    rubrics: dict[str, str],
) -> tuple[dict | None, list[dict]]:
    posting = decision.job.posting
    role = role_description(posting.raw_text)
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
        "Give a brief job-specific reason before scoring.\n"
        f"Allowed tracks: {', '.join(allowed)}\n"
        f"Work alignment rubrics\n{rubrics_text}\n"
        f"Career goals\n{json.dumps(profile.goals, ensure_ascii=False)}\n"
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

    required, _ = qualification_inputs(posting.raw_text)
    _, duties = qualification_inputs(role)
    work_cap = work_ceiling(duties)
    if work.track == "mle" and "ds" in allowed and operations_research_title(posting.title):
        work.track = "ds"
    if work.track == "mle" and re.search(r"employee (?:engagement|development|retention)|manager effectiveness|organizational psychology",
                                         posting.title + " " + duties, re.I) and not re.search(
            r"machine learning|train(?:ing)? models|ML (?:models|systems)", duties, re.I):
        work.track = next((t for t in ("ds", "da") if t in allowed), "other")
    degree = documented_degree(profile.facts.values())
    citations = [(fact, profile.origins.get(key, "")) for key, fact in profile.facts.items()]
    requirements = list(experience_requirements(posting.raw_text, degree=degree))
    experience = max(requirements, key=lambda item: item[0], default=None)
    minimum = experience[0] if experience else None
    # Eligibility uses the least restrictive offered path. Fit uses the candidate's degree path.
    advertised = experience_requirement(posting.raw_text)
    stored = {
        "track": work.track, "work_alignment": min(work.work_alignment, work_cap), "work_mode": work.work_mode,
        "years_required": advertised[0] if advertised else None, "flags": [],
    }
    specialist = [(gap, line) for n, line in requirements if (gap := specialist_gap(n, line, citations))]
    credential = credential_gap(required, profile.facts.values(), degree)
    if credential:
        gaps = [credential, *specialist]
        return {
            **stored, "fit": 3, "evidence": list(dict.fromkeys(line for _, line in gaps)),
            "flags": [gap for gap, _ in gaps],
            "reason": " ".join(gap for gap, _ in gaps),
        }, attempts
    if work.track == "other":
        return {
            **stored, "fit": 1, "evidence": evidence_sentences(duties)[:1],
            "reason": "The primary duties fall outside the selected role tracks.",
        }, attempts

    criteria, uncovered = material_criteria(required, duties)
    if not criteria:
        return {**stored, "fit": 4, "reason": "Insufficient substantive requirements to establish a competitive fit.",
                "evidence": [], "flags": ["insufficient_requirements"]}, attempts
    choices = dict(enumerate(criteria, 1))
    count = len(choices)
    years = profile.professional_experience_years
    known = documented_years(citations) if years is None else years
    experience_gap = minimum is not None and minimum > known
    ownership = missing_ownership([*required, *duties.splitlines()], citations)
    # Keep every ID and fact. Put method-specific evidence before generic résumé headings.
    ranked = sorted(profile.facts, reverse=True, key=lambda key: max(
        relevance(line, profile.facts[key], profile.origins.get(key, "")) for line in criteria
    ))
    facts = {key: profile.facts[key] for key in ranked}
    prompt = (
        f"Evaluate all {count} numbered requirements and duties against the full resume. "
        "Each number must receive exactly one assessment. Assess every component of combined requirements, "
        "including required professional experience, field, credentials, "
        "ownership and technical depth when central. General collaboration or tool familiarity alone is weak evidence. "
        "Use the full job posting to understand scope and treat explicitly preferred experience as optional. "
        "For each check put the closest resume ID or null when no relevant example exists. "
        "Prefer the same substantive method and scope over a generic shared word such as model. "
        "One accomplishment does not establish years in a specialty. "
        f"Professional years across all fields: {years if years is not None else 'unknown'}. "
        f"Applicable minimum years: {minimum if minimum is not None else 'unstated'}. "
        "If resume_id is null, return an empty supporting_ids list and describe the specific missing "
        "qualification in material_gap. Never leave both resume_id and material_gap null. "
        "A combined requirement may cite one or two additional supporting_ids for distinct components. "
        "Set material_gap to null when the resume shows the underlying work at a plausible scope. Equivalent tasks "
        "and outcomes count across titles and industries. Shared tools, incomplete ownership or materially smaller "
        "scope can leave a gap. For a material gap, identify the specific essential skill or scope still missing. "
        "Interpret contributions precisely. 'Supported a launch by building a model' documents building the model. "
        "Independent projects can show technical skills and project ownership. Count them as paid experience "
        "only when the resume describes them that way.\n"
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
                raise ValueError("Describe the material gap for a requirement without resume evidence.")
            if check.material_gap is not None and not check.material_gap.strip():
                raise ValueError("Each material gap must be specific and nonempty.")

    review, review_attempts = _assess(
        model, decision.job.id, "qualifications", prompt, _qualification_schema(choices, facts, count),
        QualificationAssessment, check_qualifications, max_tokens=max(544, 96 * count + 128),
    )
    for attempt in review_attempts:
        attempt["requirements"] = choices
        attempt["remaining_criteria"] = uncovered
    attempts.extend(review_attempts)
    if review is None:
        return None, attempts

    exceeds = 0
    absent_scope = set()
    for check in review.checks:
        cited = [k for k in [check.resume_id, *check.supporting_ids] if k]
        requirement = choices[check.requirement]
        if cited and not check.material_gap:
            primary, *extra = [(profile.facts[key], profile.origins.get(key, "")) for key in cited]
            gap = _scope_gap(requirement, *primary, extra)
            if gap:
                check.material_gap = gap
                if re.search(r"monitor|troubleshoot|maintain|on.call|reliability", requirement, re.I):
                    absent_scope.add("operations")
                if re.search(r"deploy|serving|inferen|operationaliz", requirement, re.I):
                    absent_scope.add("deployment")
    duties_text = json.dumps(criteria, ensure_ascii=False)
    scope_reasons = {}
    uncovered_gap = None
    for stage, context in (("evidence", ""), ("scope", f"Role: {posting.title}\nDuties: {duties_text}\n")):
        if experience_gap or specialist or ownership or any(check.material_gap is not None for check in review.checks):
            break
        evidence_review, evidence_attempts = _review_evidence(
            model, decision.job.id, stage, context, review, choices, profile.facts, profile.origins,
            uncovered if stage == "scope" else [],
        )
        attempts.extend(evidence_attempts)
        if evidence_review is None:
            return None, attempts
        if stage == "scope" and evidence_review.uncovered_requirement:
            uncovered_gap = evidence_review.uncovered_requirement
            break
        for check, verdict in zip(review.checks, evidence_review.verdicts, strict=True):
            if verdict.support in ("missing", "partial"):
                check.material_gap = verdict.reason
                if verdict.support == "missing":
                    check.resume_id = None
            elif stage == "scope":
                scope_reasons[check.requirement] = verdict.reason
                exceeds += verdict.support == "exceeds"

    for check in review.checks:
        if check.resume_id and not check.material_gap:
            proof = " ".join(profile.facts[k] for k in [check.resume_id, *check.supporting_ids])
            check.material_gap = _named_skill_gap(choices[check.requirement], proof)
    grounded = _grounded_qualifications(review, choices, profile.facts, exceeds)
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
    pairs = [
        (relevance(choices[c.requirement], profile.facts[key], profile.origins.get(key, "")), c, key)
        for c in review.checks if c.resume_id and not c.material_gap
        and experience_requirement(choices[c.requirement]) is None
        for key in (c.resume_id, *c.supporting_ids)
    ]
    if pairs:
        rank, best, key = max(pairs, key=lambda pair: pair[0])
        origin = profile.origins.get(key, "Resume")
        fact = shorten(profile.facts[key], width=112, placeholder="…")
        if grounded["fit"] >= 8:
            rationale = scope_reasons.get(best.requirement)
            criterion = shorten(choices[best.requirement], width=105, placeholder="…")
            grounded["reason"] = f"Direct match · {origin}: {fact} " + (rationale + " " if rationale else "") + f"Requirement: {criterion}"
            grounded["evidence"] = list(dict.fromkeys([choices[best.requirement], *grounded["evidence"]]))
        elif gaps and rank[0]:
            grounded["reason"] += f" Related · {origin}: {fact}"
        if grounded["fit"] >= 8 or (gaps and rank[0]):
            review_attempts[-1]["displayed_evidence"] = {"requirement": best.requirement, "resume_id": key}
    if work_cap < work.work_alignment:
        work_reason = "Deployment, monitoring, or routine operating duties dominate the substantive work."
    else:
        work_reason = work.reason
    grounded["reason"] = f"Work: {work_reason} Fit: {grounded['reason']}"
    return {**stored, **grounded}, attempts


def _named_skill_gap(requirement, proof):
    """Topical similarity alone cannot establish explicitly named, mandatory tools or credentials."""
    req = requirement.casefold()
    tools = [name for name in ("SQL", "Python", "Tableau", "Power BI", "R", "SAS", "Looker")
             if re.search(r"\b"+name+r"\b", requirement, re.I)]
    if tools:
        supports = [bool(re.search(r"\b"+name+r"\b", proof, re.I)) for name in tools]
        if re.search(r"\bor\b", req):
            if any(supports):
                return None
            if re.search(r"similar|equivalent", req) and re.search(r"dashboard|business intelligence|visualization|looker", proof, re.I):
                return None
            if len(tools)==1 and not re.search(r"similar|equivalent", req):
                return None  # The other alternative may be a method or credential.
        if not all(supports):
            return "The cited facts do not document the required tools."
    return None


def _scope_gap(requirement, fact, origin, extra=()):
    citations = [(fact, origin), *extra]
    fact = " ".join(f for f, _ in citations)
    production = re.compile(r"\b(?:production|enterprise.scale|operationaliz\w*|at scale|scalable (?:model )?(?:serving|inference)|on.call)\b", re.I)
    operations = re.compile(r"\b(?:deploy\w*|inferenc\w*|serving|monitor\w*|maintain\w*|reliabil\w*|operationaliz\w*|scale[ds]?|operat(?:ed|ing)|on.call)\b", re.I)
    operating_system = re.search(r"model serving|deployed models|inference infrastructure|ML infrastructure|"
                                 r"infrastructure.{0,50}(?:monitor|reliability|scale)", requirement, re.I)
    if (production.search(requirement) or operating_system) and operations.search(requirement) and not re.search(r"\bor equivalent\b", requirement, re.I):
        negative = re.search(r"(?:no|never|not|without)\b.{0,30}\b(?:deployed|production|operated|maintained)\b", fact, re.I)
        documented = production.search(fact) or re.search(r"\b(?:customers|live traffic|active users|on.call)\b", fact, re.I)
        if operating_system and not production.search(requirement):
            documented = documented or re.search(r"infrastructure|deployed models|serving systems?", fact, re.I)
        if negative or not (documented and operations.search(fact)):
            return "Production or operating scope is undocumented in the cited example."
    if re.search(r"\b(?:reinforcement learning|RL) environments?\b", requirement, re.I) and not re.search(
            r"reinforcement learning|\bRL\b|reward function|policy gradient", fact, re.I):
        return "Building reinforcement-learning environments is undocumented in the cited example."
    minimum = experience_requirement(requirement)
    if minimum and (gap := specialist_gap(*minimum, citations)):
        return gap
    return method_gap(requirement, fact)


def _review_evidence(
    model: LocalModel,
    job_id: int,
    stage: str,
    context: str,
    review: QualificationAssessment,
    criteria: dict[int, str],
    facts: dict[str, str],
    origins: dict[str, str],
    remaining: list[str],
) -> tuple[EvidenceReview | ScopeReview | None, list[dict]]:
    pairs = [
        {"requirement": criteria[check.requirement], "resume": facts[check.resume_id], "provenance": origins.get(check.resume_id, "Resume"),
         "additional": [{"text": facts[k], "provenance": origins.get(k, "Resume")} for k in check.supporting_ids]}
        for check in review.checks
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
        try:
            output = model.complete(request, schema, max_tokens=max_tokens)
            parsed = output_type.model_validate_json(output)
            check(parsed)
            assessment = parsed
        except ValidationError:
            error = "Completion did not match the triage schema."
            failure_kind = "validation"
            invalid_response = True
        except ValueError as problem:
            failure_kind = "validation"
            error = str(problem)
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
            "job_id": job_id, "score_revision": SCORE_REVISION, "at": datetime.now(UTC).isoformat(),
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
        if failure_kind in {"timeout", "context"}:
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
    review: QualificationAssessment, choices: dict[int, str], facts: dict[str, str], exceeds: int,
) -> dict:
    gaps = [check for check in review.checks if check.material_gap is not None]
    cited_fact = None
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
    else:
        fit = 8 + min(exceeds, 2)
        # A single accomplishment illustrates a task. Years of experience depend on the employment dates.
        task_checks = [check for check in review.checks if experience_requirement(choices[check.requirement]) is None]
        if task_checks:
            check = task_checks[0]
            label = "Resume evidence"
            cited_fact = facts[check.resume_id]
        else:
            check = review.checks[0]
            label = "Check employment dates"
    role_evidence = choices[check.requirement]
    reason = f"{label} for “{shorten(role_evidence, width=115, placeholder='…')}”."
    if cited_fact is not None:
        reason += " " + shorten(cited_fact, width=145, placeholder="…")
    return {
        "fit": fit,
        "reason": reason,
        "evidence": [choices[check.requirement] for check in review.checks],
        "flags": [choices[check.requirement] for check in gaps],
    }
