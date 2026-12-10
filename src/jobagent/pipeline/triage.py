from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from time import monotonic
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from jobagent.db import save_job_score
from jobagent.pipeline.filters import EligibilityDecision, TrackRule, filter_database, load_filter_policy
from jobagent.providers.local import LocalModel, LocalModelError, local_base_url


class TriageScore(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    track: Literal["da", "ds", "mle", "other"]
    years_required: float | None = Field(ge=0, le=80, allow_inf_nan=False)
    work_mode: Literal["remote", "hybrid", "onsite"] | None
    fit: int = Field(ge=1, le=5)
    reason: str = Field(min_length=1, max_length=240)
    evidence: list[str] = Field(min_length=1, max_length=3)
    profile_evidence: list[str] = Field(max_length=3)
    flags: list[str] = Field(max_length=5)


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


def load_profile(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    bullets = data.get("bullets") if isinstance(data, dict) else None
    if not isinstance(bullets, list) or not bullets:
        raise ValueError(f"{path} must contain a nonempty bullets list with id and text fields.")
    profile = {}
    for bullet in bullets[:10]:
        if not isinstance(bullet, dict):
            raise ValueError("Each resume bullet must contain an id and text.")
        identifier, text = bullet.get("id"), bullet.get("text")
        if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 64:
            raise ValueError("A resume bullet has a missing or invalid id.")
        if identifier in profile or not isinstance(text, str) or not text.strip():
            raise ValueError("Resume bullets must have unique ids and nonempty text.")
        profile[identifier] = " ".join(text.split())[:220]
    return profile


def triage_database(
    db_path: Path,
    config_path: Path,
    profile_path: Path,
    *,
    limit: int | None = None,
) -> TriageRun:
    policy = load_filter_policy(config_path)
    candidates = [candidate for candidate in filter_database(db_path, policy) if candidate.eligible]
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
                    job_id = work[future].job.id
                    score, attempts = future.result()
                    for attempt in attempts:
                        trace.write(json.dumps(attempt, ensure_ascii=False) + "\n")
                    trace.flush()
                    if score is None:
                        failed.append((job_id, attempts[-1]["error"]))
                    else:
                        scored += save_job_score(db_path, job_id, model.model, score.model_dump())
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
    profile: dict[str, str],
    rubrics: dict[str, str],
) -> tuple[TriageScore | None, list[dict]]:
    posting = decision.job.posting
    raw = posting.raw_text.encode("utf-8")[:5500].decode("utf-8", errors="ignore")
    excerpt = f"{posting.title}\n{posting.location or ''}\n{raw}"
    allowed = ", ".join(decision.tracks)
    rubrics_text = "\n".join(f"{track}: {rubrics[track]}" for track in decision.tracks)
    prompt = (
        f"Choose from these tracks: {allowed}. da means data analysis, ds means applied data science, "
        "and mle means ML engineering or research. Choose the track based on the job duties, "
        "even if the candidate is missing qualifications. Use other only if the job itself is outside "
        "the allowed tracks, with fit at most 3. Score candidate fit from 1 to 5 using the resume "
        "and rubrics. 1 is a clear mismatch, 3 is plausible with important gaps, "
        "4 is a strong match, and 5 is an exceptional match. Use null when years or work mode is unstated. "
        "In evidence, copy 1 to 3 short phrases verbatim from the posting below. "
        "In profile_evidence, copy relevant resume IDs. Use at least one ID for fit 4 or 5. "
        "Give a short one-line reason and put meaningful gaps in flags.\n"
        f"Rubrics\n{rubrics_text}\n"
        f"Resume facts by ID\n{json.dumps(profile, ensure_ascii=False)}\n"
        f"Job posting\n{excerpt}"
    )
    schema = _job_schema(decision.tracks, profile, _quote_choices(excerpt))
    attempts = []
    for attempt in range(1, 3):
        request = prompt if attempt == 1 else (
            "Retry with valid JSON, exact contiguous posting quotes and only the supplied resume IDs.\n" + prompt
        )
        started = monotonic()
        output = None
        score = None
        error = None
        try:
            output = model.complete(request, schema)
            parsed = TriageScore.model_validate_json(output)
            _check_score(parsed, excerpt, decision.tracks, profile)
            score = parsed
        except ValidationError:
            error = "Completion did not match the triage schema."
        except (LocalModelError, ValueError) as problem:
            error = str(problem)
        attempts.append({
            "job_id": decision.job.id,
            "model": model.model,
            "attempt": attempt,
            "prompt_hash": sha256(request.encode()).hexdigest(),
            "latency_ms": round((monotonic() - started) * 1000),
            "output": output,
            "error": error,
        })
        if score is not None:
            return score, attempts
    return None, attempts


def _quote_choices(excerpt: str) -> list[str]:
    choices = {}
    for part in re.split(r"\n|(?<=[.!?])\s+", excerpt):
        quote = part.strip()
        if len(quote) > 140:
            quote = quote[:140].rsplit(" ", 1)[0]
        if len(quote) >= 8:
            choices[quote] = None
    quotes = list(choices)
    if len(quotes) <= 24:
        return quotes
    return [quotes[index * (len(quotes) - 1) // 23] for index in range(24)]


def _job_schema(tracks: tuple[str, ...], profile: dict[str, str], quotes: list[str]) -> dict:
    base = TriageScore.model_json_schema()
    fields = base["properties"]
    return {
        "anyOf": [
            {
                **base,
                "properties": {
                    **fields,
                    "track": {"type": "string", "enum": choices},
                    "fit": {**fields["fit"], "maximum": max_fit},
                    "evidence": {**fields["evidence"], "items": {"type": "string", "enum": quotes}},
                    "profile_evidence": {
                        **fields["profile_evidence"],
                        "items": {"type": "string", "enum": list(profile)},
                    },
                },
            }
            for choices, max_fit in ((list(tracks), 5), (["other"], 3))
        ],
    }


def _check_score(score: TriageScore, excerpt: str, tracks: tuple[str, ...], profile: dict[str, str]) -> None:
    if score.track not in (*tracks, "other") or (score.track == "other" and score.fit >= 4):
        raise ValueError("Completion selected an invalid track or fit.")
    if not score.reason.strip() or len(score.reason.splitlines()) != 1:
        raise ValueError("The fit reason must be one nonempty line.")
    if any(len(quote.strip()) < 8 or quote not in excerpt for quote in score.evidence):
        raise ValueError("A quote was missing from the supplied posting.")
    if any(identifier not in profile for identifier in score.profile_evidence):
        raise ValueError("A cited resume ID was missing from the supplied profile.")
    if score.fit >= 4 and not score.profile_evidence:
        raise ValueError("A strong fit must cite at least one resume fact.")
