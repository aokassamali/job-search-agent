"""Deterministic checks that do not depend on which six criteria the model reviewed."""

from calendar import month_abbr
from datetime import UTC, datetime
import re

from jobagent.pipeline.descriptions import administrative_criterion, candidate_parts, degree_levels, degree_requirement


HYBRID_VERSION = 3
CRITERIA_VERSION = 6


_UNFINISHED = re.compile(
    r"\b(?:candidate|student|pursuing|in progress|expected|preparing for|expired|pending|coursework|studying for|"
    r"without|not|no longer)\b",
    re.I,
)
_ABD = re.compile(r"\b(?:ABD|all[- ]but[- ]dissertation)\b", re.I)
_ALTERNATIVE = re.compile(
    r"\b(?:preferred|optional|desirable|a plus|not required|or (?:an? )?(?:equivalent|comparable|commensurate|"
    r"(?:relevant |work )?experience)|in lieu of|may substitute|ability to obtain|eligible for|can obtain)\b",
    re.I,
)
_LICENSES = {
    "CPA": r"CPA|certified public accountant",
    "CFA": r"CFA|chartered financial analyst",
    "PMP": r"PMP|project management professional",
    "RN": r"RN|registered nurse",
    "professional engineering license": r"professional engineer(?:ing)? licen[cs]e|licensed professional engineer|P\.?E\.? licen[cs]e",
    "medical license": r"medical licen[cs]e|licen[cs]e to practice medicine",
    "professional license": r"professional licen[cs](?:e|ure)",
    "bar admission": r"bar (?:membership|admission)|admi(?:tted|ssion) to (?:the )?(?:\w+ )?bar",
}
_INDIRECT = re.compile(
    r"\b(?:mentored|supervised|recruited|work(?:ing|ed)? with|collaborat\w* with|advised)\b", re.I
)
_MONTH_YEAR = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(20\d{2})\b", re.I,
)


def _cohort_gap(line, facts):
    # Exact cohorts only. Graduation by a deadline, intervals and preferences
    # allow other dates and stay with the normal evidence assessment.
    match = re.search(r"\b(?:graduation date (?:of|in)|must graduate in) (?:either )?(.+)", line, re.I)
    if not match:
        return False
    dates = re.split(r"\s+or\s+", match[1].strip(" ."), flags=re.I)
    if not all(_MONTH_YEAR.fullmatch(d) for d in dates):
        return False
    allowed = set(_MONTH_YEAR.findall(match[1].lower()))
    return not any(
        allowed.intersection(_MONTH_YEAR.findall(f.lower()))
        and (degree_levels(f) or re.search(r"\b(?:degree|graduat\w*|education|university|college)\b", f, re.I))
        and not _INDIRECT.search(f) for f in facts
    )


def documented_degree(facts) -> int:
    levels = set()
    for fact in facts:
        for clause in re.split(r"[\n;|]", fact):
            if _UNFINISHED.search(clause) or _INDIRECT.search(clause):
                continue
            levels.update(degree_levels(clause))
    return max(levels, default=0)


def credential_gap(required, facts, degree):
    """Check common credential families. Leave field equivalency to the evidence review."""
    facts = list(facts)
    for line in required:
        if _ALTERNATIVE.search(line):
            continue
        if _cohort_gap(line, facts):
            return "Required graduation date is undocumented.", line
        minimum = degree_requirement(line)
        # An explicit doctoral route can narrow the generic term "advanced degree".
        if re.search(r"\b(?:ph\.?d\.?|doctorate)\s+or\s+(?:ABD|all[- ]but[- ]dissertation)\b", line, re.I) and not (
            degree_levels(re.sub(r"\badvanced degree\b", "", line, flags=re.I)) & {1, 2}
        ):
            if degree < 3 and not any(_ABD.search(f) and not _INDIRECT.search(f)
                                      and not _UNFINISHED.search(re.sub(r"\b(?:candidate|student)\b", "", f, flags=re.I))
                                      for f in facts):
                return "Required PhD or all-but-dissertation status is undocumented.", line
            minimum = None
        if minimum and degree < minimum:
            label = ("", "bachelor's degree", "master's degree", "doctorate")[minimum]
            return f"Required {label} or higher is undocumented.", line
        names = [name for name, pattern in _LICENSES.items() if re.search(rf"\b(?:{pattern})\b", line, re.I)]
        if names and not _INDIRECT.search(line) and not re.search(r"\b(?:support|advise|CPA firm)\b", line, re.I):
            missing = [
                name
                for name in names
                if not any(
                    re.search(rf"\b(?:{_LICENSES[name]})\b", f, re.I)
                    and not _UNFINISHED.search(f)
                    and not _INDIRECT.search(f)
                    for f in facts
                )
            ]
            alternative = bool(re.search(r"\bor\b", line, re.I))
            if missing and (len(missing) == len(names) or not alternative):
                description = (" or " if alternative else " and ").join(missing)
                return f"Required credential undocumented ({description}).", line
    return None


_MONTHS = {m.lower(): i for i, m in enumerate(month_abbr) if m}
_DATES = re.compile(r"\b([A-Za-z]{3})[a-z]* (\d{4})\s*[–—-]\s*(?:([A-Za-z]{3})[a-z]* (\d{4})|(present))", re.I)
_SPECIALTIES = (
    (
        "optimization",
        r"operations research|(?:complex |combinatorial |mathematical |discrete )?optimization|"
        r"mathematical programming|metaheuristics?",
        r"(?:operations research|optimization) (?:scientist|analyst|engineer|researcher)",
    ),
    (
        "machine learning",
        r"machine learning|ML engineer\w*",
        r"(?:machine learning|ML) (?:engineer|scientist|researcher)",
    ),
    ("software engineering", r"software engineer\w*", r"software (?:engineer|developer)"),
    ("data science", r"data scien\w*", r"data scientist"),
)


def _specialty(line):
    # Accept alternatives between fields, not alternatives between methods or employment settings.
    if re.search(r"\bor (?:a )?(?:related field|analytics|consulting|business|finance|statistics)\b", line, re.I):
        return None
    line = re.sub(
        r"\b(?:search engine|conversion rate|performance|cost|query) optimization\b", "", line, flags=re.I
    )
    fields = [field for field in _SPECIALTIES if re.search(rf"\b(?:{field[1]})\b", line, re.I)]
    return fields[0] if len(fields) == 1 else None


def documented_years(citations, specialty=None):
    """Union dated roles by month. An isolated task never establishes the duration of a specialty."""
    months = set()
    longest = 0
    today = datetime.now(UTC)
    now = today.year * 12 + today.month
    for text, source in citations:
        if source.startswith(("Independent project", "Education")):
            continue
        if specialty:
            field = specialty[1]
            stated = re.search(
                rf"\b(\d+(?:\.\d+)?)\+? years? (?:of |in |as (?:an? )?)?(?:(?:professional|research|industry) )?"
                rf"(?:experience (?:in |with |as (?:an? )?))?(?:{field})\b",
                text,
                re.I,
            )
            if stated:
                longest = max(longest, float(stated[1]))
        elif not source.startswith(("Employment", "Internship")):
            continue
        for dates in _DATES.finditer(text):
            if specialty and not re.search(
                rf"\b(?:{specialty[2]})\b", source + " " + text[: dates.start()][-90:], re.I
            ):
                continue
            start = _MONTHS.get(dates[1].lower())
            end = today.month if dates[5] else _MONTHS.get(dates[3].lower())
            if start and end:
                end_year = today.year if dates[5] else int(dates[4])
                months.update(range(int(dates[2]) * 12 + start, min(end_year * 12 + end, now)))
    return max(longest, len(months) / 12)


def specialist_gap(years, requirement, citations):
    field = _specialty(requirement)
    if field and documented_years(citations, field) < years:
        return f"{years:g} years of {field[0]} experience are undocumented."
    return None


_OWNERSHIP = {
    "code reviews": r"\b(?:code reviews?|review(?:ed|ing)? (?:others['’]? |production )?code|review(?:ed|ing)? (?:PRs|pull requests))\b",
    "maintained pipelines": r"\b(?:maintain\w*|operat(?:e|ed|ing)|own(?:ed|ing)?)\b.{0,60}\b(?:ETLs?|(?:data )?pipelines?)\b",
    "metrics ownership": r"\b(?:owner(?:ship)?|own(?:ed|ing)?|defin(?:e|ed|ing))\b.{0,55}\b(?:metrics|KPIs)\b",
}


def metric_definition_only(line):
    return bool(re.search(r"\bdefin(?:e|ed|ing)\b.{0,55}\b(?:metrics|KPIs)\b", line, re.I)
                and not re.search(r"\b(?:owner(?:ship)?|own(?:ed|ing)?)\b", line, re.I))


def gap_category(gap, line):
    """A missing tool or unresolved equivalent is still a gap, never a free pass."""
    if gap == "ownership" and metric_definition_only(line):
        # Defining a metric is still a substantive task. Let reviewers judge the
        # evidence for it without assuming responsibility for a whole system.
        return "scope"
    if gap == "credential":
        if re.search(r"\b(?:certifi\w*|credential|licen[cs]\w*|clearance)\b", line, re.I):
            return gap
        degree = degree_levels(line) or re.search(r"\bdegree\b", line, re.I)
        if degree and re.search(r"\bor (?:an? )?equivalent\b", line, re.I):
            return "scope"
        if not degree and re.search(r"\b(?:platforms?|tools?|software|frameworks?|APIs?)\b", line, re.I):
            return "tool"
    return gap


def misattributed_ownership(assessment):
    """Only retry an old ownership finding if its actual supporting text changed."""
    return assessment.get("criteria_version", 1) < 6 and any(
        c.get("gap") == "ownership" and candidate_parts(line) != [line]
        for c in assessment.get("checks", []) if (line := c.get("requirement"))
    )


def needs_criteria_review(assessment, fit=None):
    """Limit upgrades to affected earlier assessments and plausible near misses."""
    version = assessment.get("criteria_version", 1)
    if version >= CRITERIA_VERSION:
        return False
    if misattributed_ownership(assessment):
        return True
    if version >= 5:
        return False
    checks = assessment.get("checks", [])
    if version < 2:
        for check in checks:
            line, gap = check.get("requirement", ""), check.get("gap")
            if gap and (administrative_criterion(line) or gap_category(gap, line) != gap):
                return True
    if version >= HYBRID_VERSION:
        parts = assessment.get("components", {})
        if parts.get("second_look") or parts.get("decision") not in {"limited", "incomplete", "unresolved"}:
            return False
        if set(parts.get("limits", [])) & {"credential", "total tenure", "specialist tenure", "ownership",
                                          "uncovered requirement", "operating scope"}:
            return False
    flags = [gap_category(c["gap"], c.get("requirement", "")) for c in checks if c.get("gap")]
    # Two disputed checks out of three produced a preliminary 5 even when
    # both had concrete evidence. The local screen will check that proof.
    two_disputed = version >= HYBRID_VERSION and fit == 5 and len(flags) == 2 and len(checks) == 3
    return ((fit in (6, 7) or two_disputed) and 1 <= len(flags) <= 2 and len(flags) < len(checks)
            and not {"credential", "tenure", "ownership"}.intersection(flags))


def _model_lifecycle(line):
    """Require explicit model delivery and responsibility after launch in the same account."""
    return (re.search(r"\bmodels?\b", line, re.I)
            and re.search(r"\b(?:production|live traffic|deployed|in prod)\b", line, re.I)
            and re.search(r"\b(?:deploy\w*|ship\w*|launch\w*)\b", line, re.I)
            and re.search(r"\b(?:maintain\w*|monitor\w*|operat(?:e|ed|ing)|retrain\w*|"
                          r"own\w*.{0,35}(?:after launch|post.launch|in production))\b", line, re.I))


def missing_ownership(lines, citations):
    """Check distinct operating duties independently of a combined SQL/Python match."""
    duties = [line for raw in lines for line in candidate_parts(raw)]
    professional = [fact for fact, source in citations if not source.startswith(("Independent project", "Education"))]
    gaps = {
        label: line
        for label, pattern in _OWNERSHIP.items()
        if not any(re.search(pattern, fact, re.I) for fact in professional)
        for line in duties
        if re.search(pattern, line, re.I)
        # Defining a metric still goes through evidence and scope review. It
        # doesn't automatically require prior end-to-end ownership of a system.
        if label != "metrics ownership" or not metric_definition_only(line)
    }
    for line in duties:
        if (re.search(r"\b(?:experience|track record|you(?:'ve|’ve| have))\b", line, re.I)
                and _model_lifecycle(line) and not _ALTERNATIVE.search(line)
                and not any(_model_lifecycle(f) and not _UNFINISHED.search(f) for f in professional)):
            gaps["production model ownership"] = line
            break
    return gaps


_METHODS = (
    r"experiment\w*|a/b|randomi[sz]\w*|causal\w*|controlled trials?|treatment effects?|difference.in.differences",
    r"optimi[sz]a\w*|(?:integer|linear|mathematical) programming|operations research|metaheuristics?|MILP|MIP|scheduling algorithms?",
    r"forecast\w*|time series",
    r"credit|trading|crypto\w*|digital assets",
    r"machine learning|ml|model evaluation",
    r"ETL|data pipelines?",
    r"code reviews?",
    r"pricing",
    r"budget\w*|financial planning",
)


def method_gap(requirement, evidence):
    """Catch unrelated citations for explicitly requested methods, allowing alternative methods."""
    if re.search(r"\b(?:or|equivalent|preferred)\b", requirement, re.I):
        return None
    for action, methods in (
        (
            r"(?:design|run|conduct|analy[sz]e)\w*\b.{0,45}\b(?:experiments?|experimentation|a/b tests?)",
            _METHODS[0],
        ),
        (
            r"(?:develop|build|solve|design)\w*\b.{0,45}\b(?:optimization (?:problems?|models?)|linear programs?)",
            _METHODS[1],
        ),
    ):
        if re.search(rf"\b{action}\b", requirement, re.I) and not re.search(rf"\b(?:{methods})\b", evidence, re.I):
            return "The cited evidence does not document the requested method."
    return None


def relevance(requirement, fact, origin):
    """Rank related evidence for display. Similarity alone never awards fit points."""
    methods = sum(
        1
        for p in _METHODS
        if re.search(rf"\b(?:{p})\b", requirement, re.I) and re.search(rf"\b(?:{p})\b", fact, re.I)
    )
    common = set(re.findall(r"\w{5,}", requirement.lower())) & set(re.findall(r"\w{5,}", fact.lower()))
    common -= {"experience", "years", "using", "business", "model", "models", "analysis", "across", "including"}
    return methods, len(common), origin.startswith("Employment")
