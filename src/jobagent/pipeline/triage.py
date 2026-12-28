"""Live revision 6 scoring. One private worker, with a durable budget shared across stages."""

from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
import json
from pathlib import Path
import re

from jobagent.db import SCORE_REVISION, connect_db, save_job_score, serialized_stage, visible_jobs
from jobagent.pipeline import experiment
from jobagent.pipeline.descriptions import experience_minimum
from jobagent.pipeline.filters import EligibilityDecision, TrackRule, application_effort, evaluate_job, filter_database, load_filter_policy
from jobagent.pipeline.freshness import freshness
from jobagent.pipeline.matching import Requirements
from jobagent.pipeline.us_locations import arrangement, resolve_us
from jobagent.pipeline.qualifications import credential_gap
from jobagent.release import RELEASED, SECOND_LOOK
from jobagent.pipeline.selection import (
    _rank_key, incomplete_jobs, preferred_place, priority, selection_pool, selection_rules, verify_finalists,
)
from jobagent.providers import nemotron
from jobagent.providers.local import CompletionTimeout, ContextLimit, LocalModelError, local_base_url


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
    deferred: int = 0
    capped: bool = False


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


NIGHTLY_LIMIT = 400
RATING_OUTAGE = "the Nemotron scorer timed out"


def _exhausted(path, day):
    with connect_db(path, read_only=True) as db:
        return bool(db.execute("""SELECT 1 FROM runs WHERE kind='inference' AND run_date=?
                                  AND json_extract(counts,'$.scores')>=?""", (day, NIGHTLY_LIMIT)).fetchone())


def _reserve(path, day):
    """Claim a job before any requests. A crash consumes its allowance too."""
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO runs(kind,run_date,status) VALUES('inference',?,'succeeded')", (day,))
        return bool(db.execute("""UPDATE runs SET counts=json_set(counts,'$.scores',coalesce(json_extract(counts,'$.scores'),0)+1)
            WHERE kind='inference' AND run_date=? AND coalesce(json_extract(counts,'$.scores'),0)<?""",
                               (day, NIGHTLY_LIMIT)).rowcount)


def _incomplete(path, day, ids):
    """Protect only this batch, never previously completed scores in the same group."""
    with connect_db(path) as db:
        db.execute("""INSERT INTO runs(kind,run_date,status,counts)
            VALUES('inference',?1,'succeeded',json_object('incomplete_jobs',json(?2)))
            ON CONFLICT(kind,run_date) DO UPDATE SET counts=json_set(
                json_remove(counts,'$.incomplete_tiers'),'$.incomplete_jobs',json(?2))""",
                   (day, json.dumps(sorted(ids))))


def _work_mode(decision):
    posting = decision.job.posting
    if decision.location_status == "us_office":
        return resolve_us(posting.location, posting.raw_text).mode
    if decision.location_status == "us_remote":
        return "remote"
    return arrangement(posting.location or "", posting.raw_text)


def _score_job(model, decision, profile, rubrics, floor):
    job = decision.job.posting
    context = {"profile": asdict(profile), "rubrics": rubrics}
    item = {"title": job.title, "text": job.raw_text, "tracks": decision.tracks}
    probabilities = model.predict(context, item)
    odds = nemotron.match(probabilities, floor)
    facts = profile.facts.values()
    credential = credential_gap(Requirements.extract(job.raw_text).required, facts, posting=job.raw_text)
    assessment = dict(scorer=nemotron.NAME, head_sha256=model.fingerprint, distributions=probabilities, match=odds)
    if credential:
        assessment["credential_block"] = dict(reason=credential[0], requirement=credential[1])
    return dict(track=decision.tracks[0], work_mode=_work_mode(decision), years_required=experience_minimum(job.raw_text),
                work_alignment=nemotron.mode(probabilities["work"]), fit=nemotron.mode(probabilities["fit"]),
                reason=credential[0] if credential else f"Nemotron match probability {odds:.1%}.",
                evidence=[credential[1]] if credential else [], flags=[], assessment=assessment)


def _input_key(job):
    return experiment.digest([SCORE_REVISION, job.posting.title, job.posting.raw_text])


def _age(job, policy, now):
    return freshness(job.posting.posted_at, job.first_seen_at, job.posting.source, now, policy.timezone)


def _preferred(job, policy):
    p = job.posting
    return preferred_place(p.location, p.raw_text, None, policy)


def scoring_queue(db_path, policy, now, *, skip_ids=(), rescore=False, rechecks_only=False):
    policy = policy.for_database(db_path)
    day = policy.pick_date(now)
    with connect_db(db_path, read_only=True) as db:
        skip_ids = set(skip_ids)
        skip_ids.update(int(key) for key, in db.execute("""
            SELECT t.key FROM runs, json_each(counts, '$.timeouts') t
            WHERE kind='inference' AND run_date=? AND t.value>=2""", (day,)))
        too_long = dict(db.execute("""SELECT job_id,fingerprint FROM triage_checkpoints
            WHERE phase='work' AND json_extract(result,'$.nemotron_context')=1"""))
        visible = list(visible_jobs(db, day, now))
        released = dict(db.execute(f"""SELECT j.id,a.status FROM jobs j JOIN {RELEASED} r ON r.job_id=j.id
            LEFT JOIN job_availability a ON a.job_id=j.id AND a.url=j.url"""))
    groups = {i: [] for i in range(SECOND_LOOK, 3)}

    def skip(job):
        return job.id in skip_ids or job.id in too_long and too_long[job.id] == _input_key(job)

    for job, track in visible:
        if skip(job):
            continue
        # Use the same ordered track matching as new postings, regardless of posting age.
        current = evaluate_job(job, policy, cutoff=now - timedelta(days=policy.max_age_days), delivered=True)
        if current.reason == "excluded_employer":
            continue
        if policy.scope == "us":
            status = current.location_status or policy.location_status(job.posting.location, job.posting.raw_text)
            if status in ("outside", "uncertain"):
                continue
        if current.tracks:
            groups[-1].append(current)
        elif track in {t.name for t in policy.tracks}:
            p = job.posting
            groups[-1].append(EligibilityDecision(job, *application_effort(p.url, p.ats or p.source), "eligible", (track,)))
    if released or not rechecks_only:
        for candidate in filter_database(db_path, policy, now=now, include_scored=rescore):
            job = candidate.job
            if candidate.eligible and not skip(job):
                if job.id in released:
                    if released[job.id] != "closed":
                        groups[SECOND_LOOK].append(candidate)
                    continue
                if rechecks_only:
                    continue
                age = _age(job, policy, now)
                group = 2 if age.tier > 2 else 0 if _preferred(job, policy) else 1
                groups[group].append(candidate)

    def newest(candidate):
        age = _age(candidate.job, policy, now)
        return age.newest_first, candidate.job.id

    for group, jobs in groups.items():
        if group != -1:
            jobs.sort(key=newest)
    return groups


@serialized_stage
def triage_database(db_path, config_path, profile_path, *, limit=None, rescore=False, all_eligible=False,
                    now=None, server=None, report_calls=None, report_score=None, rechecks_only=False,
                    before_search=False, skip_ids=(), report_deferred=None, run_timeouts=None):
    now = now or datetime.now(UTC)
    policy, rules = load_filter_policy(config_path, db_path), selection_rules(config_path)
    day = policy.pick_date(now)
    groups = scoring_queue(db_path, policy, now, skip_ids=skip_ids, rescore=rescore,
                           rechecks_only=rechecks_only)
    attempted = saved = calls = invalid = deferred = 0
    failures = []
    capped = False
    if run_timeouts is None:
        run_timeouts = []
    retry_id = None

    def full(waiting=()):
        verify_finalists(db_path, policy, rules, now)
        with connect_db(db_path, read_only=True) as db:
            ranks, cached, _, _ = selection_pool(db, policy, rules, now, checked_only=True)
        if not ranks:
            return True
        if len(cached) < len(ranks):
            return False
        last = _rank_key(cached[len(ranks)-1], set(), now, policy)[:4]
        for candidate in waiting:
            job = candidate.job
            age = _age(job, policy, now)
            best = (*priority(1, _preferred(job, policy), age, policy.order), False, age.newest_first)
            if best <= last:
                return False
        return True

    with ExitStack() as stack:
        model = None
        with connect_db(db_path, read_only=True) as db:
            pending = incomplete_jobs(db, day, now, policy.timezone)
        waiting = {c.job.id for tier, jobs in groups.items() if tier != -1 for c in jobs}
        if not rechecks_only:
            if not waiting.intersection(pending):
                pending.clear()
            _incomplete(db_path, day, pending)
        for tier, candidates in groups.items():
            if not candidates or before_search and tier > 0:
                continue
            ids = {c.job.id for c in candidates}
            if tier >= 0 and not (all_eligible or rescore or ids & pending) and full(candidates):
                continue
            protect = tier != -1 and not rechecks_only
            if protect:
                _incomplete(db_path, day, pending | ids)
            for candidate in candidates:
                job = candidate.job
                if limit is not None and attempted >= limit:
                    break
                if model is None:
                    if _exhausted(db_path, day):
                        capped = True
                        break
                    try:
                        profile = load_profile(profile_path)
                        rubrics = {track.name: _read_rubric(track, db_path.parent) for track in policy.tracks}
                    except (OSError, ValueError, RecursionError):
                        raise nemotron.Unavailable("the profile could not be read") from None
                    try:
                        model = stack.enter_context((server or nemotron.worker)(db_path.parent))
                    except OSError as exc:
                        raise nemotron.Unavailable("the Nemotron server could not start") from exc
                if not _reserve(db_path, day):
                    capped = True
                    break
                attempted += 1
                if job.id == retry_id:
                    retry_id = None
                p = job.posting
                floor = policy.alignment_floor(p.location, p.raw_text, p.salary_bands, rules.alignment)
                before = getattr(model, "calls", 0)
                try:
                    score = _score_job(model, candidate, profile, rubrics, floor)
                except CompletionTimeout:
                    run_timeouts.append(job.id)
                    with connect_db(db_path) as db:
                        strikes, = db.execute("""
                            UPDATE runs SET counts=json_set(counts,?1,coalesce(json_extract(counts,?1),0)+1)
                            WHERE kind='inference' AND run_date=?2 RETURNING json_extract(counts,?1)
                        """, (f"$.timeouts.{job.id}", day)).fetchone()
                    if strikes >= 2:
                        if report_deferred:
                            report_deferred(job.id, "rating timed out")
                        else:
                            failures.append((job.id, "rating timed out"))
                    if len(run_timeouts) >= 2:
                        raise nemotron.Unavailable(RATING_OUTAGE) from None
                    if strikes == 1:
                        # Finish the other jobs in this tier first. Re-enter through _reserve.
                        candidates.append(candidate)
                        retry_id = job.id
                    continue
                except ContextLimit:
                    with connect_db(db_path) as db:
                        db.execute("""INSERT OR REPLACE INTO triage_checkpoints VALUES(?,'work',?,?)""",
                                   (job.id, _input_key(job), json.dumps(dict(nemotron_context=True))))
                    deferred += 1
                    if report_deferred:
                        report_deferred(job.id, "input too long")
                    continue
                except nemotron.Unavailable:
                    raise
                except LocalModelError as exc:
                    invalid += 1
                    if report_deferred:
                        report_deferred(job.id, "incomplete rating")
                    else:
                        failures.append((job.id, str(exc)))
                    continue
                finally:
                    calls += getattr(model, "calls", before + 2) - before
                    if report_calls:
                        report_calls(calls, invalid)
                passed = score["work_alignment"] >= floor and not score.get("assessment", {}).get("credential_block")
                callback = partial(report_score, tier < 0, passed, score["fit"]) if report_score else None
                saved += save_job_score(db_path, job.id, nemotron.NAME, score, refresh_unshown=rescore,
                                        visible_at=now if tier == -1 else None, pick_date=day,
                                        expected_posting=p, on_saved=callback)
            else:
                if protect:
                    waiting.difference_update(ids)
                    if not waiting.intersection(pending):
                        pending.clear()
                    _incomplete(db_path, day, pending)
            if capped or limit is not None and attempted >= limit:
                break
    if retry_id is not None:  # The limit was reached before the retry.
        if report_deferred:
            report_deferred(retry_id, "rating timed out")
        else:
            failures.append((retry_id, "rating timed out"))
    filled = not capped and full()
    return TriageRun(attempted, saved, tuple(failures), calls, invalid, filled, deferred,
                     capped or (not filled and _exhausted(db_path, day)))
