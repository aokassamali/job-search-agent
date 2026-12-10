from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
from textwrap import shorten
from time import monotonic
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from jobagent.db import save_job_score
from jobagent.pipeline.descriptions import (
    doctorate_requirement,
    documents_doctorate,
    evidence_sentences,
    experience_minimum,
    qualification_inputs,
    role_description,
)
from jobagent.pipeline.filters import EligibilityDecision, TrackRule, filter_database, load_filter_policy
from jobagent.providers.local import LocalModel, LocalModelError, local_base_url


class WorkAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    track: Literal["da", "ds", "mle", "biz", "other"]
    work_mode: Literal["remote", "hybrid", "onsite"] | None
    reason: str = Field(min_length=1, max_length=160)
    work_alignment: int = Field(ge=1, le=5)


class RequirementAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    requirement: int
    resume_id: str | None
    material_gap: str | None = Field(min_length=1, max_length=180)


class QualificationAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    checks: list[RequirementAssessment] = Field(min_length=1, max_length=3)


class EvidenceVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    supported: bool
    reason: str = Field(min_length=1, max_length=160)


class EvidenceReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    verdicts: list[EvidenceVerdict] = Field(min_length=1, max_length=3)


@dataclass(frozen=True)
class TriageSettings:
    base_url: str
    model: str | None
    parallel_slots: int


@dataclass(frozen=True)
class TriageRun:
    queued: int
    scored: int
    failed: tuple[tuple[int, str], ...]


@dataclass(frozen=True)
class CandidateProfile:
    facts: dict[str, str]
    goals: tuple[str, ...]
    experience_years_upper_bound: float | None


def load_profile(path: Path) -> CandidateProfile:
    data = json.loads(path.read_text(encoding="utf-8"))
    bullets = data.get("bullets") if isinstance(data, dict) else None
    if not isinstance(bullets, list) or not bullets:
        raise ValueError(f"{path} must contain a nonempty bullets list with id and text fields.")
    profile = {}
    for bullet in bullets:
        if not isinstance(bullet, dict):
            raise ValueError("Each resume bullet must contain an id and text.")
        identifier, text = bullet.get("id"), bullet.get("text")
        if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 64:
            raise ValueError("A resume bullet has a missing or invalid id.")
        if identifier in profile or not isinstance(text, str) or not text.strip():
            raise ValueError("Resume bullets must have unique ids and nonempty text.")
        profile[identifier] = " ".join(text.split())
    goals = data.get("goals", [])
    if not isinstance(goals, list) or any(not isinstance(goal, str) or not goal.strip() for goal in goals):
        raise ValueError("Resume profile goals must be a list of nonempty strings.")
    years = data.get("experience_years_upper_bound")
    if years is not None and (type(years) not in (int, float) or not 0 <= years <= 80):
        raise ValueError("Resume profile experience_years_upper_bound must be a number from 0 to 80.")
    return CandidateProfile(profile, tuple(" ".join(goal.split())[:240] for goal in goals[:5]), years)


def triage_database(
    db_path: Path,
    config_path: Path,
    profile_path: Path,
    *,
    limit: int | None = None,
    rescore: bool = False,
) -> TriageRun:
    policy = load_filter_policy(config_path)
    now = datetime.now(UTC)
    pick_date = policy.pick_date(now)
    candidates = [
        candidate for candidate in filter_database(db_path, policy, now=now, include_scored=rescore)
        if candidate.eligible
    ]
    candidates = candidates[:limit]
    if not candidates:
        return TriageRun(0, 0, ())

    profile = load_profile(profile_path)
    settings = _load_settings(config_path)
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
    with httpx.Client(timeout=120, trust_env=False, follow_redirects=False) as client:
        model = LocalModel.connect(client, settings.base_url, settings.model)
        with ThreadPoolExecutor(max_workers=settings.parallel_slots) as pool:
            work = {
                pool.submit(_score_job, model, candidate, profile, rubrics): candidate
                for candidate in candidates
            }
            with trace_path.open("a", encoding="utf-8") as trace:
                for future in as_completed(work):
                    job = work[future].job
                    score, attempts = future.result()
                    for attempt in attempts:
                        trace.write(json.dumps(attempt, ensure_ascii=False) + "\n")
                    trace.flush()
                    if score is None:
                        failed.append((job.id, attempts[-1]["error"]))
                    else:
                        scored += save_job_score(
                            db_path, job.id, model.model, score, refresh_unshown=rescore, pick_date=pick_date,
                        )
    return TriageRun(len(candidates), scored, tuple(sorted(failed)))


def _load_settings(config_path: Path) -> TriageSettings:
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
    return TriageSettings(local_base_url(base_url), model, slots)


def _read_rubric(track: TrackRule, data_dir: Path) -> str:
    local = data_dir / track.rubric
    path = local if local.is_file() else Path("sample_data") / track.rubric
    return path.read_text(encoding="utf-8")[:1000].strip()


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
        "DA is data analysis, DS is applied data science, MLE is machine learning engineering or research, "
        "and BIZ is business operations, strategy or finance. People research with surveys, statistics or R/Python "
        "is outside MLE. Use other when the core work is outside the allowed tracks. A 5 is a close match to "
        "the explicitly preferred work, 4 is a substantial match, 3 is acceptable adjacent work, "
        "and 1 or 2 is a poor match. A role mainly involving planning or financial reporting can be acceptable "
        "without being a strong preference. Apply the 3/5 anchor when the role's primary duties belong there. "
        "Use null for an unstated work mode. Onsite locations alone don't imply remote. "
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

    required, duties = qualification_inputs(role)
    degree = doctorate_requirement(required)
    minimum = experience_minimum(role)
    stored = {
        "track": work.track, "work_alignment": work.work_alignment, "work_mode": work.work_mode,
        "years_required": minimum, "flags": [],
    }
    if degree and not any(map(documents_doctorate, profile.facts.values())):
        return {
            **stored, "fit": 2, "evidence": [degree],
            "reason": "The required doctorate is missing from the documented resume.",
        }, attempts
    if work.track == "other":
        return {
            **stored, "fit": 1, "evidence": evidence_sentences(duties)[:1],
            "reason": "The primary duties fall outside the selected role tracks.",
        }, attempts

    criteria = required or evidence_sentences(duties) or [posting.title]
    # Keep the choice list compact. The reviewer also sees the whole posting and resume.
    choices = dict(enumerate(list(dict.fromkeys(criteria))[:24], 1))
    count = min(len(choices), 3)
    prompt = (
        f"Evaluate {count} distinct core job {'requirements' if required else 'responsibilities'} "
        "from the numbered list against the full resume. Select the most job-specific and demanding ones "
        "that determine whether the candidate could do the core work. Include qualifications about scope, "
        "ownership and technical depth when central. General collaboration or tool familiarity alone is weak evidence. "
        "Use the full job posting to understand scope and treat explicitly preferred experience as optional. "
        "For each check put the closest resume ID or null when no relevant example exists. "
        "Set material_gap to null when the resume shows the underlying work at a plausible scope. Equivalent tasks "
        "and outcomes count across titles and industries. Shared tools, incomplete ownership or materially smaller "
        "scope can leave a gap. For a material gap, identify the specific essential skill or scope still missing. "
        "Interpret contributions precisely. 'Supported a launch by building a model' documents building the model. "
        "Independent projects can show technical skills and project ownership. Count them as paid experience "
        "only when the resume describes them that way.\n"
        f"Job criteria by number\n{json.dumps(choices, ensure_ascii=False)}\n"
        f"Resume facts by ID\n{json.dumps(profile.facts, ensure_ascii=False)}\n"
        f"Complete posting\n{posting.title}\n{posting.raw_text}"
    )

    def check_qualifications(review: QualificationAssessment) -> None:
        codes = {check.requirement for check in review.checks}
        if len(review.checks) != count or len(codes) != count or not codes <= choices.keys():
            raise ValueError("Assess distinct required criteria using their supplied numbers.")
        for check in review.checks:
            if check.resume_id is not None and check.resume_id not in profile.facts:
                raise ValueError("Cite a supplied resume ID for each documented qualification.")
            if check.material_gap is None and check.resume_id is None:
                raise ValueError("Describe the material gap for a requirement without resume evidence.")
            if check.material_gap is not None and not check.material_gap.strip():
                raise ValueError("Each material gap must be specific and nonempty.")

    review, review_attempts = _assess(
        model, decision.job.id, "qualifications", prompt, _qualification_schema(choices, profile.facts, count),
        QualificationAssessment, check_qualifications, max_tokens=544,
    )
    attempts.extend(review_attempts)
    if review is None:
        return None, attempts

    years = profile.experience_years_upper_bound
    experience_gap = minimum is not None and years is not None and minimum > years
    duties_text = json.dumps(evidence_sentences(duties)[:3], ensure_ascii=False)
    for stage, context in (("evidence", ""), ("scope", f"Role: {posting.title}\nDuties: {duties_text}\n")):
        if experience_gap or any(check.material_gap is not None for check in review.checks):
            break
        evidence_review, evidence_attempts = _review_evidence(
            model, decision.job.id, stage, context, review, choices, profile.facts,
        )
        attempts.extend(evidence_attempts)
        if evidence_review is None:
            return None, attempts
        for check, verdict in zip(review.checks, evidence_review.verdicts, strict=True):
            if not verdict.supported:
                check.material_gap = verdict.reason
                check.resume_id = None

    grounded = _grounded_qualifications(review, choices, profile.facts)
    if experience_gap:
        grounded["fit"] = min(grounded["fit"], 3)
        grounded["reason"] = f"The posting requests at least {minimum} years of experience. The profile documents less."
    return {**stored, **grounded}, attempts


def _review_evidence(
    model: LocalModel,
    job_id: int,
    stage: str,
    context: str,
    review: QualificationAssessment,
    criteria: dict[int, str],
    facts: dict[str, str],
) -> tuple[EvidenceReview | None, list[dict]]:
    pairs = [
        {"requirement": criteria[check.requirement], "resume": facts[check.resume_id]}
        for check in review.checks
    ]
    schema = EvidenceReview.model_json_schema()
    schema["properties"]["verdicts"].update(minItems=len(pairs), maxItems=len(pairs))
    scope_prompt = (
        "Interpret broad terms such as technical ownership in the context of this role's actual work. "
        "A finance forecast demonstrates financial analysis. Evidence of ownership for an engineering role "
        "must describe engineering work, such as designing, testing and delivering a software system. "
    ) if context else ""
    scope_rule = "A combined requirement needs evidence of each essential part. " if context else ""
    prompt = (
        "Return a separate evidence verdict for every pair, in the order shown. "
        "Set supported to true when the exact resume quote shows the required ability at plausible scope. "
        f"{scope_prompt}State the specific overlapping work or the important gap in at most 18 words per verdict. "
        f"A shared tool, verb or broad subject alone is partial. {scope_rule}"
        "When a requirement specifies both an ability and a tool, citing the tool alone leaves the ability unproven. "
        "When it lists alternatives with 'or', evidence of one alternative can suffice. Respect the stated scope. "
        "Independent work is valid when it demonstrates the actual skill at comparable scope. "
        "Equivalent work in other domains counts. 'Helped the team by writing the migration' establishes that "
        "the person wrote the migration. Writing SQL reports only partially supports designing databases with SQL. "
        "Use only the proof shown in each pair.\n"
        f"{context}Requirement and evidence pairs\n{json.dumps(pairs, ensure_ascii=False)}"
    )

    def check_evidence(result: EvidenceReview) -> None:
        if len(result.verdicts) != len(pairs) or any(not verdict.reason.strip() for verdict in result.verdicts):
            raise ValueError("Return one verdict with a reason for each supplied evidence pair.")

    return _assess(model, job_id, stage, prompt, schema, EvidenceReview, check_evidence, max_tokens=384)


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
    for attempt in range(1, 3):
        request = prompt if attempt == 1 else "Retry using valid JSON that satisfies the requested schema.\n" + prompt
        started = monotonic()
        output = None
        assessment = None
        error = None
        try:
            output = model.complete(request, schema, max_tokens=max_tokens)
            parsed = output_type.model_validate_json(output)
            check(parsed)
            assessment = parsed
        except ValidationError:
            error = "Completion did not match the triage schema."
        except (LocalModelError, ValueError) as problem:
            error = str(problem)
        attempts.append({
            "job_id": job_id,
            "model": model.model,
            "stage": stage,
            "attempt": attempt,
            "prompt_hash": sha256(request.encode()).hexdigest(),
            "latency_ms": round((monotonic() - started) * 1000),
            "output": output,
            "error": error,
        })
        if assessment is not None:
            return assessment, attempts
    return None, attempts


def _qualification_schema(choices: dict[int, str], profile: dict[str, str], count: int) -> dict:
    schema = QualificationAssessment.model_json_schema()
    assessment = schema["$defs"]["RequirementAssessment"]
    assessment["properties"]["requirement"] = {"type": "integer", "enum": list(choices)}
    assessment["properties"]["resume_id"] = {
        "anyOf": [{"type": "string", "enum": list(profile)}, {"type": "null"}],
    }
    schema["properties"]["checks"].update(minItems=count, maxItems=count)
    return schema


def _grounded_qualifications(
    review: QualificationAssessment, choices: dict[int, str], facts: dict[str, str],
) -> dict:
    gaps = [check for check in review.checks if check.material_gap is not None]
    cited = {check.resume_id for check in review.checks if check.resume_id is not None}
    if gaps:
        fit = 3 if cited else 2
        check = gaps[0]
        label = "Evidence incomplete" if check.resume_id is None else "Partial evidence"
    else:
        fit = 5 if len(cited) >= 3 else 4
        check = review.checks[0]
        label = "Resume evidence"
    role_evidence = choices[check.requirement]
    reason = f"{label} for “{shorten(role_evidence, width=115, placeholder='…')}”."
    if check.resume_id is not None:
        reason += " " + shorten(facts[check.resume_id], width=145, placeholder="…")
    return {
        "fit": fit,
        "reason": reason,
        "evidence": [choices[check.requirement] for check in review.checks],
        "flags": [choices[check.requirement] for check in gaps],
    }
