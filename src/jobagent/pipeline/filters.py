from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
import json
import re
from math import isfinite
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jobagent.db import StoredJob, read_stored_jobs
from jobagent.pipeline import exclusions
from jobagent.pipeline.descriptions import (
    exceeds_experience_limit, matches_duties, normalized_duties, operations_research_title,
)
from jobagent.pipeline.fit import _mentions, _TOOLS
from jobagent.pipeline.identity import Effort, application_effort
from jobagent.pipeline.locations import LocationStatus, classify_location
from jobagent.pipeline.us_locations import resolve_us
from jobagent.pipeline.markets import SEARCH_LOCATIONS
from jobagent.pipeline.pay import assess_salary
from jobagent.pipeline.titles import TitleMatcher, compile_query, contains_denied_term, words


DEFAULT_EXPERIENCE_CEILING = 5
_REQUIRED_TRACKS = {"da", "ds", "mle"}
_SUPPORTED_TRACKS = _REQUIRED_TRACKS | {"biz"}
@dataclass(frozen=True)
class TrackRule:
    name: str
    matches: TitleMatcher
    denied_terms: tuple[str, ...]
    rubric: str
    description_terms: tuple[str, ...]


@dataclass(frozen=True)
class UnconfirmedRule:
    max_age_hours: int = 72
    minimum_match: float = .75

    @classmethod
    def load(cls, settings):
        if "unconfirmed" not in settings:
            return None
        options = settings["unconfirmed"]
        if not isinstance(options, dict) or options.keys() - {"max_age_hours", "minimum_match"}:
            raise ValueError("Invalid selection.unconfirmed settings.")
        rule = cls(**options)
        if type(rule.max_age_hours) is not int or rule.max_age_hours < 1:
            raise ValueError("selection.unconfirmed.max_age_hours must be a positive integer.")
        if type(rule.minimum_match) not in (int, float) or not 0 <= rule.minimum_match <= 1:
            raise ValueError("selection.unconfirmed.minimum_match must be between zero and one.")
        return rule


@dataclass(frozen=True)
class TitleExclusions:
    terms: tuple[str, ...] = ()
    unless: tuple[str, ...] = ()

    @classmethod
    def load(cls, settings):
        if "title_exclusions" not in settings:
            return cls()
        rule = settings["title_exclusions"]
        if not isinstance(rule, dict) or rule.keys() != {"terms", "unless"}:
            raise ValueError("selection.title_exclusions needs exactly two lists, terms and unless.")
        for key, values in rule.items():
            if not isinstance(values, list) or any(not isinstance(v, str) or not words(v) for v in values):
                raise ValueError(f"selection.title_exclusions.{key} must be a list of nonempty phrases.")
        return cls(tuple(map(words, rule["terms"])), tuple(map(words, rule["unless"])))

    def matches(self, title):
        if not self.terms:
            return False
        padded = f" {words(title)} "
        return any(f" {t} " in padded for t in self.terms) and not any(f" {t} " in padded for t in self.unless)


@dataclass(frozen=True)
class PickOrder:
    good_match: float = .80
    bonus_24h: float = .05
    bonus_72h: float = .03
    minimum_match: float = .50

    @classmethod
    def load(cls, selection):
        options = selection.get("order", {})
        if not isinstance(options, dict) or options.keys() - cls.__annotations__.keys():
            raise ValueError("Invalid selection.order settings.")
        for key, value in options.items():
            if type(value) not in (int, float) or not 0 <= value <= 1:
                raise ValueError(f"selection.order.{key} must be between zero and one.")
        return cls(**options)


@dataclass(frozen=True)
class FilterPolicy:
    max_age_days: int
    tracks: tuple[TrackRule, ...]
    radius_miles: float = 50
    timezone: ZoneInfo = ZoneInfo("America/Los_Angeles")
    maximum_required_years: float = DEFAULT_EXPERIENCE_CEILING
    markets: tuple[str, ...] = ()
    minimum_annual_base_usd: float = 0

    core_markets: tuple[str, ...] = ()
    secondary_alignment: int = 0
    void_after_days: int = 14
    reject_after_days: int = 90
    minimum_resume_fit: int = 7
    minimum_work_alignment: int = 7
    notes: Literal["rules", "model"] = "rules"
    include_freelance_gigs: bool = False
    scope: Literal["us", "markets"] = "markets"

    excluded: exclusions.Exclusions = exclusions.EMPTY
    quiet_tools: frozenset[str] = frozenset()
    unconfirmed: UnconfirmedRule | None = None
    backups_enabled: bool = False
    title_exclusions: TitleExclusions = TitleExclusions()

    preferred_markets: frozenset[str] = frozenset()
    order: PickOrder = PickOrder()

    def for_database(self, path):
        return replace(self, excluded=exclusions.load(path))

    def posting_check(self, check, *args):
        cache = _checks.get()
        if cache is None:
            return check(*args)
        if cache.excluded is not self.excluded:
            cache.cache_clear()
            cache.excluded = self.excluded
        return cache(check, *args)

    def location_status(self, location, description):
        return classify_location(location, description, self.radius_miles, self.markets, scope=self.scope)

    def display_location(self, location, description, work_mode=None):
        if self.scope != "us":
            return location
        return resolve_us(location, description, work_mode).label

    def salary(self, encoded, description, location, *, short=False):
        return assess_salary(encoded, description, self.minimum_annual_base_usd, self.markets,
                             location or "", short=short, scope=self.scope)

    def alignment_floor(self, location, description, salary_bands, base):
        if self.scope == "us" or not self.secondary_alignment:
            return base
        core = classify_location(location, description, self.radius_miles, self.core_markets)
        if core in ("us_remote", "target_market") and assess_salary(
            salary_bands, description, self.minimum_annual_base_usd, self.core_markets, location or "",
        )[0] == "eligible":
            return base
        return max(base, self.secondary_alignment)

    def pick_date(self, now: datetime) -> str:
        return now.astimezone(self.timezone).date().isoformat()


@dataclass(frozen=True)
class EligibilityDecision:
    job: StoredJob
    ats: str
    effort: Effort
    reason: str
    tracks: tuple[str, ...] = ()
    location_status: LocationStatus | None = None
    match_source: Literal["title", "description"] | None = None
    pay_label: str | None = None

    @property
    def eligible(self) -> bool:
        return self.reason == "eligible"


def detail_priority(title, location, mode, years, policy):
    """Order the detail queue without rejecting jobs on incomplete search cards."""
    title = f" {words(title)} "
    matching = [t for t in policy.tracks if t.matches(title)]
    if matching and all(contains_denied_term(title, t.denied_terms) for t in matching):
        return 4
    floor = re.match(r"^(?:at least )?(\d+)\s*(?:\+|[-–]|years?\b)", years, re.I)
    if (floor and policy.maximum_required_years is not None
            and int(floor[1]) > policy.maximum_required_years and "preferred" not in years.lower()):
        return 4
    if location:
        where = f"Remote, {location}" if mode.lower() == "remote" else location
        if policy.location_status(where, "") == "outside":
            return 4
    if not matching:
        return 2
    if re.search(r"\b(?:sr|senior|lead|manager|head|principal|director|staff)\b", title):
        return 3
    return 0 if any(t.name in {"da", "ds"} for t in matching) else 1


def _quiet_tools(values):
    if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError("selection.quiet_tools must be a list of non-empty strings.")
    tools = set()
    for value in values:
        name = value.strip().upper()
        tool = next((key for key, start, end in _mentions(name) if start == 0 and end == len(name)), None)
        if tool not in _TOOLS:
            raise ValueError(f"selection.quiet_tools contains an unknown tool: {value!r}.")
        tools.add(tool)
    return frozenset(tools)


def load_filter_policy(path: Path, db_path: Path | None = None) -> FilterPolicy:
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict) or not isinstance(config.get("selection"), dict):
        raise ValueError(f"{path} must define selection and tracks")
    age = config["selection"].get("posting_max_age_days")
    if type(age) is not int or age < 1:
        raise ValueError("selection.posting_max_age_days must be a positive integer")
    location = config.get("location", {})
    if not isinstance(location, dict) or location.get("scope", "markets") not in ("us", "markets"):
        raise ValueError("location.scope must be us or markets.")
    preferred = location.get("preferred_markets", [])
    if not isinstance(preferred, list) or any(not isinstance(m, str) or m not in SEARCH_LOCATIONS for m in preferred):
        raise ValueError("location.preferred_markets contains an unknown metro.")
    scope = location.get("scope", "markets")
    if scope == "us":
        location = {}  # No radius, market list or secondary work cutoff applies.
    radius = location.get("radius_miles", 50)
    if type(radius) not in (int, float) or not isfinite(radius) or radius <= 0:
        raise ValueError("location.radius_miles must be a positive number")
    tracks = config.get("tracks")
    if not isinstance(tracks, dict) or not _REQUIRED_TRACKS <= tracks.keys() <= _SUPPORTED_TRACKS:
        raise ValueError("tracks must define da, ds, and mle, with optional biz")

    rules = []
    for name, track in tracks.items():
        if not isinstance(track, dict):
            raise ValueError(f"Track {name} must define a title query and deny list")
        query = track.get("title_query")
        denied_terms = track.get("deny_title_terms", [])
        if not isinstance(query, str):
            raise ValueError(f"Track {name} must define a title_query string")
        if not isinstance(denied_terms, list) or any(
            not isinstance(term, str) or not words(term) for term in denied_terms
        ):
            raise ValueError(f"Track {name} deny_title_terms must be a list of nonempty strings")
        try:
            matcher = compile_query(query)
        except ValueError as error:
            raise ValueError(f"Track {name} title_query is invalid. {error}") from error
        rubric = track.get("rubric", f"rubrics/{name}.md")
        if not isinstance(rubric, str) or not rubric or Path(rubric).is_absolute() or ".." in Path(rubric).parts:
            raise ValueError(f"Track {name} rubric must be a relative path.")
        terms = track.get("description_terms", [])
        if not isinstance(terms, list) or any(not isinstance(term, str) or not words(term) for term in terms):
            raise ValueError(f"Track {name} description_terms must be a list of nonempty strings")
        rules.append(TrackRule(name, matcher, tuple(map(words, denied_terms)), rubric, tuple(dict.fromkeys(map(words, terms)))))
    markets = location.get("markets", [])
    if not isinstance(markets, list) or any(not isinstance(m, str) or m not in SEARCH_LOCATIONS for m in markets):
        raise ValueError("location.markets contains an unknown metro.")
    floor = config["selection"].get("minimum_annual_base_usd", 0)
    if type(floor) not in (int, float) or not isfinite(floor) or floor < 0:
        raise ValueError("selection.minimum_annual_base_usd must be a nonnegative dollar amount.")
    core = location.get("core_markets", []) if markets else []
    secondary = location.get("secondary_minimum_work_alignment", 0) if markets else 0
    if not isinstance(core, list) or any(m not in markets for m in core):
        raise ValueError("location.core_markets must be a subset of location.markets.")
    if type(secondary) is not int or not 0 <= secondary <= 10 or (secondary and not core):
        raise ValueError("A secondary alignment threshold from 1 to 10 requires core markets.")
    followups = config.get("followups", {})
    if not isinstance(followups, dict):
        raise ValueError("followups must be an object.")
    quiet = followups.get("void_after_days", 14)
    reject = followups.get("reject_after_days", 90)
    if type(quiet) is not int or not 7 <= quiet <= 90:
        raise ValueError("followups.void_after_days must be a whole number from 7 to 90.")
    if type(reject) is not int or reject != 0 and not 30 <= reject <= 365:
        raise ValueError("followups.reject_after_days must be 0 or a whole number from 30 to 365.")
    stretch_rule(config["selection"])
    notes = config["selection"].get("notes", "rules")
    gigs = config["selection"].get("include_freelance_gigs", False)
    if notes not in ("rules", "model"):
        raise ValueError("selection.notes must be rules or model.")
    if type(gigs) is not bool:
        raise ValueError("selection.include_freelance_gigs must be true or false.")
    return FilterPolicy(age, tuple(rules), radius, schedule_timezone(config), experience_ceiling(config),
                        tuple(dict.fromkeys(markets)), floor, tuple(core), secondary, quiet, reject,
                        *score_cutoffs(config["selection"]), notes, gigs, scope,
                        exclusions.load(db_path) if db_path else exclusions.EMPTY,
                        quiet_tools=_quiet_tools(config["selection"].get("quiet_tools", [])),
                        preferred_markets=frozenset(preferred), order=PickOrder.load(config["selection"]),
                        title_exclusions=TitleExclusions.load(config["selection"]),
                        unconfirmed=UnconfirmedRule.load(config["selection"]), backups_enabled="backups" in config)


def integer_setting(settings: dict, name: str, default: int, lower: int, upper: int) -> int:
    value = settings.get(name, default)
    if type(value) is not int or not lower <= value <= upper:
        requirement = f"equal {lower}" if lower == upper else f"be an integer from {lower} to {upper}"
        raise ValueError(f"selection.{name} must {requirement}.")
    return value


@dataclass(frozen=True)
class StretchRule:
    work: int
    fit: int
    probability: float
    limit: int

    def accepts(self, row):
        if row["work_alignment"] < self.work or row["fit"] != self.fit:
            return False
        fit = json.loads(row["assessment"]).get("distributions", {}).get("fit", [])
        return len(fit) == 10 and sum(fit[6:]) >= self.probability


def stretch_rule(settings):
    options = settings.get("stretch", {})
    if not isinstance(options, dict) or options.keys() - {
        "minimum_work_alignment", "resume_fit", "minimum_fit_probability", "max_daily",
    }:
        raise ValueError("Invalid selection.stretch settings.")
    probability = options.get("minimum_fit_probability", .30)
    if type(probability) not in (int, float) or not 0 <= probability <= 1:
        raise ValueError("selection.stretch.minimum_fit_probability must be between zero and one.")
    return StretchRule(integer_setting(options, "minimum_work_alignment", 8, 1, 10),
                       integer_setting(options, "resume_fit", 6, 1, 6), probability,
                       integer_setting(options, "max_daily", 1, 0, 1))


def score_cutoffs(settings):
    scale = settings.get("score_scale", 5 if "minimum_fit" in settings else 10)  # Configs written before schema 5 use five-point cutoffs.
    if type(scale) is not int or scale not in (5, 10):
        raise ValueError("selection.score_scale must be 5 or 10.")
    multiplier = 10 // scale
    min_fit = multiplier * integer_setting(
        settings, "minimum_resume_fit", settings.get("minimum_fit", 7 // multiplier), 1, scale,
    )
    min_alignment = multiplier * integer_setting(settings, "minimum_work_alignment", 7 // multiplier, 1, scale)
    return max(7, min_fit), max(7, min_alignment)


def experience_ceiling(config: dict) -> float:
    value = config.get("selection", {}).get("maximum_required_experience_years", DEFAULT_EXPERIENCE_CEILING)
    if type(value) not in (int, float) or not 0 <= value <= 80:
        raise ValueError("selection.maximum_required_experience_years must be a number from 0 to 80.")
    return value


def schedule_timezone(config: dict) -> ZoneInfo:
    try:
        return ZoneInfo(config.get("schedule", {}).get("timezone", "America/Los_Angeles"))
    except (ValueError, TypeError, AttributeError, ZoneInfoNotFoundError) as error:
        raise ValueError("Set schedule.timezone to a valid timezone.") from error


def filter_database(
    path: Path,
    policy: FilterPolicy,
    *,
    now: datetime | None = None,
    include_scored: bool = False,
) -> list[EligibilityDecision]:
    policy = policy.for_database(path)
    current = now if now is not None else datetime.now(UTC)
    cutoff = current - timedelta(days=policy.max_age_days)
    return [
        evaluate_job(job, policy, cutoff=cutoff)
        for job in read_stored_jobs(path, include_scored=include_scored, pick_date=policy.pick_date(current))
    ]


_checks = ContextVar("jobagent_content_checks", default=None)


@contextmanager
def filter_session():
    """Share pure posting checks across pages in one run. Never cache eligibility or actions."""
    if _checks.get() is not None:
        yield
        return
    # Exclusions, posting content and credential checks share the same lifetime.
    @lru_cache(maxsize=3 * 8192)
    def cache(check, *args):
        return check(*args)

    cache.excluded = None
    token = _checks.set(cache)
    try:
        yield
    finally:
        _checks.reset(token)
        cache.cache_clear()


def initial_rejection(job: StoredJob, policy: FilterPolicy, cutoff: datetime, *, delivered=False) -> str | None:
    """Checks shared by the full screen and the count of current employer exclusions."""
    posting = job.posting
    if job.already_seen and not delivered:
        return "already_seen"
    if posting.expires_at is not None and posting.expires_at <= (cutoff + timedelta(days=policy.max_age_days)).timestamp():
        return "closed"
    if not delivered and posting_expired(posting.posted_at, job.first_seen_at, cutoff, policy.timezone):
        return "too_old"
    if policy.posting_check(policy.excluded.check, posting.company, posting.title, posting.raw_text).excluded:
        return "excluded_employer"
    return None


def evaluate_job(job: StoredJob, policy: FilterPolicy, *, cutoff: datetime, scored_years: float | None = None, delivered=False) -> EligibilityDecision:
    posting = job.posting
    ats, effort = application_effort(posting.url, posting.ats or posting.source)
    if reason := initial_rejection(job, policy, cutoff, delivered=delivered):
        return EligibilityDecision(job, ats, effort, reason)

    # A changed listing, policy or experience estimate must get a fresh decision.
    content = policy.posting_check(_check_content, posting, policy, scored_years, delivered)
    return EligibilityDecision(job, ats, effort, *content)


_FREELANCE = re.compile(r"\b(?:independent contractors?|freelanc(?:e|ers?|ing))\b", re.I)
_AI_TASK = re.compile(
    r"\b(?:assess|evaluat|review|rat|rank|grad|annotat|compar|train|fine[- ]?tun)(?:e|es|s|ing|ion)?\s+"
    r"(?:the quality of |the |our )?(?:"
    r"AI[- ]generated (?:materials?|content|responses?|answers?|outputs?|text|code)|"
    r"(?:(?:AI |language )?model|AI|LLM)[ -](?:outputs?|answers?|responses?|predictions?)|"
    r"(?:generative AI|AI|machine learning|(?:large )?language) models?|LLMs?)\b", re.I,
)


def freelance_gig(title, text):
    """Require both the worker's arrangement and an explicit AI task."""
    body = title + "\n" + text
    if not _FREELANCE.search(body) or not _AI_TASK.search(body):
        return False
    for clause in re.split(r"[.!?;\n]", body):
        if _FREELANCE.search(clause) and not re.search(
            r"\b(?:no|not|never|manage|oversee|coordinate|work with|support|used by|team of|customers are|"
            r"services for|tools for|marketplace for)\s+(?:an? |our )?(?:independent contractor|freelanc)",
            clause, re.I,
        ):
            return True
    return False


def _check_content(posting, policy, scored_years, delivered):
    if not delivered and policy.title_exclusions.matches(posting.title):
        return ("excluded_title",)
    if not policy.include_freelance_gigs and freelance_gig(posting.title, posting.raw_text):
        return ("freelance_gig",)
    title = f" {words(posting.title)} "
    title_matches = {track.name for track in policy.tracks if track.matches(title)}
    if operations_research_title(posting.title):
        title_matches.add("ds")
    duties = normalized_duties(posting.raw_text)
    matched = [
        track for track in policy.tracks
        if track.name in title_matches or matches_duties(duties, track.description_terms)
    ]
    if not matched:
        return ("title_mismatch",)
    tracks = tuple(track.name for track in matched if not contains_denied_term(title, track.denied_terms))
    if not tracks:
        return ("title_denied",)
    match_source = "title" if title_matches.intersection(tracks) else "description"

    location_status = policy.location_status(posting.location, posting.raw_text)
    reason = {
        "outside": "outside_location",
        "uncertain": "uncertain_location",
        "within_radius": "eligible",
        "target_market": "eligible",
        "us_office": "eligible",
        "us_remote": "eligible",
    }[location_status]
    if reason == "eligible" and exceeds_experience_limit(posting.raw_text, policy.maximum_required_years, scored_years):
        reason = "required_experience_above_limit"
    pay_label = None
    if reason == "eligible" and policy.minimum_annual_base_usd:
        reason, pay_label = policy.salary(posting.salary_bands, posting.raw_text, posting.location)
    return reason, tracks, location_status, match_source, pay_label


def posting_timestamp(posted_at: str | None, first_seen_at: str) -> datetime | None:
    return _timestamp(posted_at) or _timestamp(first_seen_at)


def posting_expired(posted_at: str | None, first_seen_at: str, cutoff: datetime, zone: ZoneInfo) -> bool:
    published = posting_timestamp(posted_at, first_seen_at)
    if published is None:
        return False
    if posted_at == published.date().isoformat():
        # Date-only publications qualify through their entire cutoff day.
        return published.date() < cutoff.astimezone(zone).date()
    return published < cutoff


def _timestamp(value: str | None) -> datetime | None:
    if value:
        try:
            date = datetime.fromisoformat(value)
            if value == date.date().isoformat():
                return date.replace(tzinfo=UTC)
            return date if date.tzinfo is not None else None
        except ValueError:
            pass
    return None
