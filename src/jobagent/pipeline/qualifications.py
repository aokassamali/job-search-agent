"""Deterministic checks that do not depend on which six criteria the model reviewed."""

from calendar import month_abbr
from datetime import UTC, datetime
import re

from jobagent.pipeline.titles import words
from jobagent.pipeline.descriptions import (
    candidate_parts, degree_levels, qualification_inputs, qualification_sections, _NEGATED, _OPTIONAL_CRITERION, _criterion_parts,
    _DEGREE, _SENTENCE, administrative_criterion,
)


HYBRID_VERSION = 3
CRITERIA_VERSION = 7


_UNFINISHED = re.compile(
    r"\b(?:candidate|student|pursuing|in progress|expected|preparing for|expired|pending|coursework|studying for|"
    r"without|not|no longer)\b",
    re.I,
)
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


_HELD_NOTE = "Requires a security clearance at the start."
_OBTAIN_NOTE = "Needs a security clearance you'd have to obtain."
_CHECK_NOTE = "Check whether a clearance is required."
_STATEMENT = re.compile(_SENTENCE.pattern + r"|;\s*|(?<=clearance)\s+(?=you must\b)|,? but (?=[^;]*\bclearance\b)", re.I)


def clearance_check(posting):
    """Read whole fields and preserve their original wording as evidence."""
    if not re.search(r"clearance|secret|ts/|polygraph", posting, re.I):
        return None
    warning = None
    for mode, paragraph in qualification_sections(posting):
        if mode == "preferred":
            continue
        for quote in _STATEMENT.split(paragraph):
            s = words(quote)
            level = re.search(r"\b(?:t ?s sci|(?:active|current|top) secret|polygraph)\b|^secret$", s)
            if not level and "clearance" not in s.split():
                continue
            if (administrative_criterion(quote) or _OPTIONAL_CRITERION.search(s) or _NEGATED.search(s)
                    or re.search(r"public trust|customs|clearance of|career transition|positions with a clearance|"
                                 r"when relevant include|priority consideration|not required|\b(?:none|n a\b)", s)):
                continue
            if "required for start no clearance type" in s:
                warning = _OBTAIN_NOTE, quote
            elif re.search(r"\bno (?:active|current|security|secret|clearance)\b|clearance(?: required(?: for start)?)? no\b", s):
                continue
            elif re.search(r"\b(?:(?:may|might) (?:be |need|require)|(?:some|certain) positions)", s):
                warning = warning or (_CHECK_NOTE, quote)
            elif (re.search(r"\b(?:obtain\w*|eligible|will sponsor|after (?:hire|day 1))\b", s)
                  and not re.search(r"\b(?:active|current|secret)\b.+\b(?:and|with)\b.+\bobtain\b", s)):
                warning = _OBTAIN_NOTE, quote
            elif level or re.search(r"\b(?:secret|[ql]|active|current)\b", s) or (
                re.search(r"^clearance\b|\b(?:security|a) clearance\b", s) and re.search(r"\b(?:requires?|required|must|yes)\b", s)
            ):
                return _HELD_NOTE, quote
    return warning


_UNCLEAR = re.compile(
    r"\b(?:may|might|pursuing|towards?|considered|welcome|encouraged|helpful|beneficial|"
    r"advantage|would be|could|useful|valued?|an asset|potentially|if applicable|a benefit|acceptable)\b", re.I,
)


def uncertain_credential(line):
    return bool(_UNCLEAR.search(line) and not _ALTERNATIVE.search(line) and not _INDIRECT.search(line)
                and any(re.search(rf"\b(?:{p})\b", line, re.I) for p in _LICENSES.values()))


_DEGREE_FOR_EXPERIENCE = re.compile(
    _DEGREE.pattern + r"(?:\s+degree)?(?:\s+in\s+[\w &-]{1,60})?\s+"
    r"(?:(?:may|can|could|will)\s+(?:substitute for|be substituted for|replace)|"
    r"substitutes for|replaces|in lieu of|instead of)\s+(?:[\w+’'-]+\s+){0,8}experience\b", re.I,
)


def degree_warning(posting, degree):
    names = ("", "a bachelor's", "a master's", "a doctorate")
    for mode, paragraph in qualification_sections(posting):
        for line in _criterion_parts(paragraph):
            level = min(degree_levels(line), default=0)
            if level <= degree or _INDIRECT.search(line) or _DEGREE_FOR_EXPERIENCE.search(line):
                continue
            target = names[level] + (" degree" if level < 3 else "")
            if mode == "preferred" or _OPTIONAL_CRITERION.search(line):
                verb = "Prefers"
            elif re.search(r"\b(?:not required|in lieu of)\b", line, re.I):
                continue
            elif _UNCLEAR.search(line) or _ALTERNATIVE.search(line) or re.search(r"\b(?:if|counts? towards?)\b", line, re.I):
                return line, f"Check whether {target} is required."
            else:
                verb = "Asks for"
            listed = f" Your resume lists {names[degree]}." if degree else ""
            return line, f"{verb} {target}.{listed}"


def selection_block(posting, assessment):
    """Only license and cohort decisions need the original résumé evidence."""
    saved = assessment.get("credential_block")
    if saved and (line := saved.get("requirement")) and document_gap([line], ()):
        # Reuse the original evidence only while its requirement still applies.
        if line in qualification_inputs(posting)[0]:
            return saved
    if (check := clearance_check(posting)) and check[0] == _HELD_NOTE:
        return dict(reason=check[0], requirement=check[1])


def credential_gap(required, facts, *, posting=""):
    if gap := document_gap(required, facts):
        return gap
    if (check := clearance_check(posting or "\n".join(required))) and check[0] == _HELD_NOTE:
        return check


def document_gap(required, facts):
    facts = list(facts)
    for line in (s for part in required for s in _criterion_parts(part)):
        if _ALTERNATIVE.search(line) or _OPTIONAL_CRITERION.search(line):
            continue
        if _cohort_gap(line, facts):
            return "Required graduation date is undocumented.", line
        names = [name for name, pattern in _LICENSES.items() if re.search(rf"\b(?:{pattern})\b", line, re.I)]
        if names and not _UNCLEAR.search(line) and not _INDIRECT.search(line) and not re.search(
            r"\b(?:support|advise|CPA firm|pursuing|towards?|may|obtain\w*|ability to earn|eligible|"
            r"candidates? (?:are )?welcome|a bonus)\b", line, re.I,
        ) and (re.search(r"\b(?:required|must|mandatory|requires?|hold|active|current|valid|maintain)\b", line, re.I)
               or re.match(r"^(?:an? )?(?:" + "|".join(_LICENSES.values()) + r")\b", line, re.I)):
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


_V6_SCOPE = {
    "code reviews": r"\b(?:code reviews?|review(?:ed|ing)? (?:others['’]? |production )?code|review(?:ed|ing)? (?:PRs|pull requests))\b",
    "maintained pipelines": r"\b(?:maintain\w*|operat(?:e|ed|ing)|own(?:ed|ing)?)\b.{0,60}\b(?:ETLs?|(?:data )?pipelines?)\b",
}
_METRICS = re.compile(r"\b(?:owner(?:ship)?|own(?:ed|ing)?|defin(?:e|ed|ing))\b.{0,55}\b(?:metrics|KPIs)\b", re.I)

_REVIEW = re.compile(
    r"\b(?:(?:code|PR|pull request)[ -]reviews?|review(?:ed|ing)? (?:others['’]? |production )?(?:code|PRs|pull requests))\b", re.I,
)
_REVIEW_LEADERSHIP = re.compile(
    r"\b(?:(?:lead(?:s|ing)?|led|guid(?:e[ds]?|ing)|overse(?:e|eing)|oversaw|direct(?:ed|ing)?) "
    r"(?:(?:the|team['’]s|technical|peer|regular|team|our) ){0,3}(?:code|PR|pull request)[ -]reviews?|"
    r"(?:mentor(?:s|ed|ing)?|coach(?:es|ed|ing)?|guid(?:e[ds]?|ing)|provide (?:technical )?guidance to) "
    r"(?!(?:by|from) )(?:(?:\w+ ){0,4}(?:engineers?|developers?|teammates?|peers|others|staff|team|analysts?|scientists?)|"
    r"through|via|during)|technical leadership(?:,? (?:through|via|by|during|in|including|for))|"
    r"(?:set(?:ting)?|rais(?:e[ds]?|ing)|establish(?:ed|ing)?) (?:[\w'’-]+ ){0,5}(?:standards?|bar)|"
    r"conduct(?:ed|ing|s)? (?:team code[ -]reviews?|(?:\w+ ){0,3}code[ -]reviews? "
    r"(?:for|across|to help|to support|and (?:help|guide|advise)) "
    r"(?:[\w'’-]+ ){0,4}(?:teams?|engineers|developers|others|peers|teammates)))\b", re.I,
)

_OPERATE = (
    r"build(?:s|ing)?|built|creat(?:e[ds]?|ing)|develop(?:s|ed|ing)?|implement(?:s|ed|ing)?|"
    r"maintain(?:s|ed|ing)?|operat(?:e[ds]?|ing)|own(?:s|ed|ing)?|run(?:s|ning)?|ran|manag(?:e[ds]?|ing)"
)
_PIPELINE_ACTION = re.compile(
    rf"(?<![\w-])(?:{_OPERATE})\b(?:(?:, *(?:and )?| and )(?:{_OPERATE})\b)*", re.I,
)
_PIPELINE = re.compile(r"\b(?:pipelines?|(?:ETL|ELT)(?:/(?:ETL|ELT))? (?:jobs?|workflows?|processes?))\b", re.I)
_OBJECT_BREAK = re.compile(
    r"(?<![-\w])(?:for|from|by|of|with|on|about|to|through|in|into|using|across|via|over|that|which|who|where|"
    r"including|spanning|relying|use|monitor|analy[sz]e|support|help|assist|and you)(?![-\w])", re.I,
)
_COMMERCIAL = re.compile(
    r"\b(?:sales|bookings?|partners?(?:hips?)?|acquisitions?|M\s*&\s*A|corporate development|targets?|"
    r"deals?|candidates?|qualified|prospects?|leads?|opportunit(?:y|ies)|recruit\w*|talent|marketing|"
    r"revenue|business development|sourcing|fundraising|quotas?|territory)\b", re.I,
)
_PIPELINE_REPORT = re.compile(
    r"(?:[ -]|(?:, *| and )(?:[\w-]+ ){1,5})(?:report(?:s|ing)?|reviews?|forecast\w*|dashboards?|metrics?|prioriti[sz]ation|"
    r"visibility|analytics|coverage|status|tracking)\b|(?: [\w&-]+){1,6} reporting\b", re.I,
)
_INDIRECT_PIPELINE = re.compile(
    r"\b(?:knowledge|understanding|awareness|familiarity|exposure|best practices|how to|"
    r"contribut(?:e|ing) to|participat(?:e|ing) in)\b.{0,80}$|"
    r"\b(?:we|they|group|teams?|department|manager|architect|other people) (?:will |who |that )?$", re.I,
)
_INDIRECT_ACTION = re.compile(
    r"\b(?:help(?:s|ing|ed)?|assist(?:s|ing|ed)?|support(?:s|ing|ed)?|learn(?:ing)?|"
    r"rely(?:ing)? on|depend(?:ing)? on|not|never|won['’]t|don['’]t|led by|receiv(?:e|ing))\b.{0,60}$|"
    r"\b(?:apply(?:ing)?|follow(?:ing)?|adhere to) (?:the )?$|"
    r"\b(?:team|department|engineers?|analysts?|scientists?|colleagues?|partners?|vendor|someone else|"
    r"another person|developers?),? (?:(?:who|which|that|will|can|to|is|are|responsible for|also|already) )*"
    rf"(?:(?:{_OPERATE}) and )?$", re.I,
)
_SUPERVISED = re.compile(r"\b(?:under|with) [^.;]{0,45}\b(?:guidance|supervision|direction|oversight)\b", re.I)
_CLAUSE = re.compile(r"[.;]|\b(?:while|whereas|but)\b|\band (?=participat|take part|contribute to)", re.I)


def _candidate_action(line, action, subject=None):
    for clause in _CLAUSE.split(line):
        if (subject and not subject.search(clause)) or _SUPERVISED.search(clause):
            continue
        for match in action.finditer(clause):
            if not _INDIRECT_ACTION.search(clause[:match.start()]):
                return True
    return False


def _owns_pipeline(line):
    """Find a pipeline in the candidate's object list, including coordinated duties."""
    for clause in _CLAUSE.split(line):
        if _SUPERVISED.search(clause):
            continue
        for pipeline in _PIPELINE.finditer(clause):
            before, after = clause[:pipeline.start()], clause[pipeline.end():]
            actions = list(_PIPELINE_ACTION.finditer(before))
            if not actions:
                continue
            verb = actions[-1]
            subject, objects = before[:verb.start()], before[verb.end():]
            if _INDIRECT_ACTION.search(subject) or _INDIRECT_PIPELINE.search(subject) or _OBJECT_BREAK.search(objects):
                continue
            if verb.group().lower() == "own" and re.search(r"\b(?:your|our|my|their) $", subject, re.I):
                continue
            # "Pipeline and readiness reviews" names reviews. A separate
            # dashboard beside a pipeline can itself be another object.
            if pipeline.group().lower().startswith("pipeline") and _PIPELINE_REPORT.match(_OBJECT_BREAK.split(after, 1)[0]):
                continue
            if _COMMERCIAL.search(objects) or (re.match(r"\s+(?:of|for|to)\b", after, re.I)
                                               and _COMMERCIAL.search(after[:60])):
                continue
            # Release automation alone is not evidence of operating data or ML systems.
            if re.search(r"\bCI/CD\b", objects, re.I) and not re.search(
                    r"\b(?:models?|ML|training|inference|data|ETL|ELT)\b", objects + after, re.I):
                continue
            return True
    return False


_OWNERSHIP = {
    "code reviews": lambda line: _candidate_action(line, _REVIEW_LEADERSHIP, _REVIEW),
    "maintained pipelines": _owns_pipeline,
    "metrics ownership": _METRICS.search,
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


def obsolete_ownership(check, version):
    """Identify a retired ownership finding without hiding other checks on the same job."""
    line = check.get("requirement")
    if (version >= 7 or check.get("gap") != "ownership" or not line
            or check.get("support") not in (None, "partial", "missing")):
        return False
    if version < 6 and candidate_parts(line) != [line]:
        return True
    return (any(re.search(pattern, line, re.I) for pattern in _V6_SCOPE.values())
            and not missing_ownership([line], []))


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
        for label, owns in _OWNERSHIP.items()
        if not any(owns(fact) for fact in professional)
        for line in duties
        if owns(line)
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
