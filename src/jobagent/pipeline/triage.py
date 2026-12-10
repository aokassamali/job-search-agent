from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
from textwrap import shorten
from time import monotonic
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from jobagent.db import connect_db, save_job_score, serialized_stage
from jobagent.pipeline.descriptions import (
    doctorate_requirement,
    documents_doctorate,
    evidence_sentences,
    experience_requirement,
    qualification_inputs,
    role_description,
)
from jobagent.pipeline.filters import EligibilityDecision, TrackRule, filter_database, load_filter_policy
from jobagent.pipeline.selection import posting_recency, selection_pool, selection_rules
from jobagent.providers.local import LocalModel, LocalModelError, local_base_url


DEFAULT_EXPERIENCE_CEILING = 5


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
    material_gap: str | None = Field(min_length=1, max_length=180)


class QualificationAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    checks: list[RequirementAssessment] = Field(min_length=1, max_length=3)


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

    verdicts: list[EvidenceVerdict] = Field(min_length=1, max_length=3)


class ScopeReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    verdicts: list[ScopeVerdict] = Field(min_length=1, max_length=3)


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
    experience_years_upper_bound: float


def load_profile(path: Path, maximum_required_years: float = DEFAULT_EXPERIENCE_CEILING) -> CandidateProfile:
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
    upper_bound = maximum_required_years if years is None else min(years, maximum_required_years)
    return CandidateProfile(profile, tuple(" ".join(goal.split())[:240] for goal in goals[:5]), upper_bound)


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
) -> TriageRun:
    policy = load_filter_policy(config_path)
    now = now or datetime.now(UTC)
    pick_date = policy.pick_date(now)
    candidates = [
        candidate for candidate in filter_database(db_path, policy, now=now, include_scored=rescore)
        if candidate.eligible
    ]
    rules = selection_rules(config_path)
    queue = sorted(((posting_recency(c.job.posting.posted_at, c.job.first_seen_at), c) for c in candidates),
                   key=lambda item: (-item[0], item[1].job.id))[:limit]
    known = []
    seats = len(queue)
    stop_when_full = not (all_eligible or rescore)
    if stop_when_full:
        with connect_db(db_path, read_only=True) as conn:
            ranks, cached, _ = selection_pool(conn, policy, rules, now)
        seats = len(ranks)
        known = sorted((posting_recency(row["posted_at"], row["first_seen_at"]) for row in cached), reverse=True)[:seats]
    if not queue or not seats:
        return TriageRun(0, 0, (), shortlist_full=stop_when_full and len(known) >= seats)
    settings = _load_settings(config_path)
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
    profile = load_profile(profile_path, settings.maximum_required_years)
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
                work = {pool.submit(_score_job, model, candidate, profile, rubrics): (stamp, candidate.job.id)
                        for stamp, candidate in batch}
                attempted += len(batch)
                for future in as_completed(work):
                    stamp, job_id = work[future]
                    score, attempts = future.result()
                    calls += len(attempts)
                    invalid += sum(attempt["invalid_response"] for attempt in attempts)
                    for attempt in attempts:
                        trace.write(json.dumps(attempt, ensure_ascii=False) + "\n")
                    trace.flush()
                    if report_calls:
                        report_calls(calls, invalid)
                    if score is None:
                        failed.append((job_id, attempts[-1]["error"]))
                    else:
                        saved = save_job_score(
                            db_path, job_id, model.model, score, refresh_unshown=rescore, pick_date=pick_date,
                        )
                        scored += saved
                        if (stop_when_full and saved and score["track"] in needed_tracks
                                and score["fit"] >= rules.fit and score["work_alignment"] >= rules.alignment):
                            known = sorted([*known, stamp], reverse=True)[:seats]
                batch = next_batch()
    return TriageRun(attempted, scored, tuple(sorted(failed)), calls, invalid, stop_when_full and len(known) >= seats)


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
    maximum = config["selection"].get("maximum_required_experience_years", DEFAULT_EXPERIENCE_CEILING)
    if type(maximum) not in (int, float) or not 0 <= maximum <= 80:
        raise ValueError("selection.maximum_required_experience_years must be a number from 0 to 80.")
    return TriageSettings(local_base_url(base_url), model, slots, maximum)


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
    experience = experience_requirement(role)
    minimum = experience[0] if experience else None
    stored = {
        "track": work.track, "work_alignment": work.work_alignment, "work_mode": work.work_mode,
        "years_required": minimum, "flags": [],
    }
    if degree and not any(map(documents_doctorate, profile.facts.values())):
        return {
            **stored, "fit": 3, "evidence": [degree],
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
    experience_gap = minimum is not None and minimum > years
    exceeds = 0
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
            if verdict.support in ("missing", "partial"):
                check.material_gap = verdict.reason
                if verdict.support == "missing":
                    check.resume_id = None
            elif stage == "scope" and verdict.support == "exceeds":
                exceeds += 1

    grounded = _grounded_qualifications(review, choices, profile.facts, exceeds)
    if experience_gap:
        gap = minimum - years
        cap = max(4, 8 - ceil(gap))
        grounded["fit"] = min(grounded["fit"], cap)
        grounded["reason"] = f"The role requires at least {minimum} years of experience. Your search uses an upper bound of {years:g} years."
        grounded["evidence"] = list(dict.fromkeys([experience[1], *grounded["evidence"]]))[:3]
        grounded["flags"].append("required_years_above_ceiling")
    return {**stored, **grounded}, attempts


def _review_evidence(
    model: LocalModel,
    job_id: int,
    stage: str,
    context: str,
    review: QualificationAssessment,
    criteria: dict[int, str],
    facts: dict[str, str],
) -> tuple[EvidenceReview | ScopeReview | None, list[dict]]:
    pairs = [
        {"requirement": criteria[check.requirement], "resume": facts[check.resume_id]}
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
        f"{context}Requirement and evidence pairs\n{json.dumps(pairs, ensure_ascii=False)}"
    )

    def check_evidence(result: EvidenceReview | ScopeReview) -> None:
        if len(result.verdicts) != len(pairs) or any(not verdict.reason.strip() for verdict in result.verdicts):
            raise ValueError("Return one verdict with a reason for each supplied evidence pair.")

    return _assess(model, job_id, stage, prompt, schema, review_type, check_evidence, max_tokens=384)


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
        invalid_response = False
        try:
            output = model.complete(request, schema, max_tokens=max_tokens)
            parsed = output_type.model_validate_json(output)
            check(parsed)
            assessment = parsed
        except ValidationError:
            error = "Completion did not match the triage schema."
            invalid_response = True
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
            "invalid_response": invalid_response,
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
