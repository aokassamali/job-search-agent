import re

from jobagent.pipeline.titles import words


_ROLE_HEADING = re.compile(
    r"(?im)^(?:about (?:the|this) (?:role|job)|the role|role overview|(?:key )?responsibilities|"
    r"what you(?:['’]ll| will) (?:do|be doing)|job (?:duties|summary))\s*:?\s*$",
)
_END_HEADING = re.compile(
    r"(?im)^(?:(?:benefits|perks and benefits|compensation(?: and benefits)?|equal opportunity|"
    r"application deadline|logistics)\s*:?\s*$|"
    r"the annual compensation range\b|at [^\n,]+, we are committed to fostering\b)",
)
_DUTY = re.compile(
    r"(?:^|:\s*|\byou (?:will|must)\s*|\byou['’]ll\s*|\bresponsible for\s*)"
    r"\s*[-•]?\s*(?:advise|analy[sz]e|architect|benchmark|build|conduct|create|define|deliver|design|develop|"
    r"estimate|evaluate|forecast|help|implement|improve|instrument|integrate|lead|manage|measure|model|"
    r"monitor|own|partner|prepare|prototype|run|ship|support|train|use|write)\b",
    re.IGNORECASE,
)
_QUALIFICATION = re.compile(
    r"\b(?:years? of experience|experience (?:with|in|building|using|leading|developing)|"
    r"background in|degree in|track record|proficiency|expertise|familiarity with|"
    r"qualifications|requirements)\b",
    re.IGNORECASE,
)
_BOILERPLATE = re.compile(
    r"\b(?:equal opportunity|diverse and inclusive workplace|we (?:strongly )?encourage (?:you|applications)|"
    r"reasonable accommodations?|competitive compensation|protected characteristic|"
    r"all qualified applicants|applicant privacy)\b",
    re.IGNORECASE,
)
_PREFERRED_HEADING = re.compile(
    r"(?im)^[ \t]*(?:preferred(?: qualifications| experience| skills)?|desired (?:characteristics|skills|qualifications)|"
    r"[^()\n]{1,100}\(preferred qualifications\)|nice[ -]to[ -]haves?|bonus(?: points| qualifications| skills)?|"
    r"strong candidates may also have experience with)\s*:?\s*$",
)
_REQUIRED_HEADING = re.compile(
    r"(?im)^[ \t]*(?:[^()\n]{1,100}\((?:minimum|required|basic) qualifications\)|"
    r"(?:minimum |required |basic )?qualifications|(?:minimum |job )?requirements|(?:required )?experience(?: required)?|must[ -]haves?|"
    r"required skills|skills (?:and|&) qualifications|essential skills|what you(?:['’]ll| will) (?:bring|need)|"
    r"what you bring|what we(?:['’]re looking| look) for(?: in you)?|you may be a good fit if(?: you)?|"
    r"we(?:['’]re| are) excited about you because(?: you(?: have| are)?)?)\s*[:.…]*\s*$",
)
_AFTER_QUALIFICATIONS = re.compile(
    r"(?im)^[ \t]*(?:representative projects|about (?:us|the company)|who we are|our history|"
    r"pay transparency|(?:estimated )?(?:annual )?(?:salary|compensation)(?: range)?)\b",
)
_OPTIONAL_CRITERION = re.compile(
    r"^(?:preferred|optional|bonus)\b|\b(?:preferred|desirable|is a (?:plus|bonus))\s*[.!]?$",
    re.IGNORECASE,
)
# A source credit, the application process and checks performed by the employer
# are not accomplishments a candidate needs to document. Retain actual clearance
# and licensing requirements, and work that involves conducting interviews.
_PROCESS = re.compile(
    r"^(?:(?:originally |first )?(?:posted|published) (?:on|via|by) \S+(?:\s*\(.*\))?$|"
    r"(?:successful )?completion of (?:an? |the )?(?:job )?interviews?\b|"
    r"(?:candidates?|applicants?|you) (?:must|will need to) (?:successfully )?(?:complete|pass) (?:an? |the )?interview\b|"
    r"(?:please )?ensure you have (?:all )?(?:the )?(?:necessary|required) documents\b|"
    r"(?:prior to|before) submitting your application\b|you can review the additional job description section\b|"
    r"all personal data will be handled\b|(?:our |the )?(?:application|interview) process\s*:)|"
    r"\b(?:shortlisted|selected|successful) (?:candidates?|applicants?) (?:will|may|would) (?:therefore )?"
    r"be subject to (?:an? |heightened |additional ){0,2}(?:security|background) checks?\b", re.I,
)
_NEGATED = re.compile(r"\b(?:is|are) (?:not|never) required\b|\bno .{1,45} experience (?:is )?required\b", re.I)
_PROMOTIONAL = re.compile(
    r"^(?:.{1,70} is a (?:global |leading ){1,2}(?:provider|leader|company|firm|.{1,45} partner)\b|"
    r"(?:building|shaping|creating) the future of .{1,75} requires (?:ambition|passion|courage)\b)", re.I,
)


def administrative_criterion(line: str) -> bool:
    return bool(_PROCESS.search(_clean(line)))


_LEARNING = re.compile(
    r"^(?:(?:you(?:'ll|’ll| will)?|continuously|continually|keep) )*"
    r"(?:(?:grow|develop|build|sharpen|expand)(?:ing)?|improv(?:e|ing)) (?:your )?(?:technical |engineering )?skills?"
    r" (?:through|via|by|with) .{0,80}\b(?:code reviews?|pairing|mentoring|guidance)\b", re.I,
)
_OTHER_OWNER = re.compile(
    r"^(?:our|the) (?:[\w-]+ ){0,3}(?:analysts|engineers|scientists|partners|team|department)"
    r" (?:will )?(?:owns?|handles?|maintains?|is responsible for|are responsible for)\b", re.I,
)
_NOT_YOURS = re.compile(r"^you (?:will not|won['’]t|do not|don['’]t) (?:own|maintain|conduct)\b", re.I)
_NEW_ACTOR = re.compile(
    r"(?<=[.!?;])\s+|(?:,\s*|\s+)(?:(?:while|but|and|whereas)\s+)?(?=you(?:\b|['’]ll)|your role\b)"
    r"|,?\s+(?:and|but)\s+(?=(?:lead|own|guide|conduct|maintain|run|review|define)\b)", re.I,
)


def candidate_parts(line: str) -> list[str]:
    """Keep verbatim candidate duties apart from learning benefits and other people's tasks."""
    if not re.search(r"\b(?:skills?|our|the|you)\b", line, re.I):
        return [line]
    parts = _NEW_ACTOR.split(line)
    # "Our analysts own metrics" alone could describe the analyst being hired.
    contrast = any(re.match(r"^(?:you|your role)\b", _clean(s), re.I) for s in parts)
    excluded = [bool(_LEARNING.match(s) or _NOT_YOURS.match(s) or (contrast and _OTHER_OWNER.match(s)))
                for s in map(_clean, parts)]
    if not any(excluded):
        return [line]
    return [s for s, skip in zip(parts, excluded) if not skip and s.strip()
            and not re.fullmatch(r"(?:an?|this is not an?) .{1,55} (?:job|role)\.?", s, re.I)]


def _criterion_parts(line):
    # Split mixed paragraphs only where needed. Keep a degree and its alternative
    # together and keep the retained wording verbatim for evidence verification.
    pieces = re.split(r"(?<=[.!?;])\s+(?!shortlisted (?:candidates|applicants)\b)|\s+[-•]\s+", line, flags=re.I)
    if not _NEGATED.search(line) and not any(administrative_criterion(s) or _PROMOTIONAL.match(s) for s in pieces):
        yield line
        return
    for part in pieces:
        if administrative_criterion(part) or _PROMOTIONAL.match(part):
            continue
        clauses = re.split(r",\s+(?:but |and )?|\s+but\s+", part) if _NEGATED.search(part) else [part]
        for clause in clauses:
            if not _NEGATED.search(clause):
                yield clause


_DEGREES = (
    r"bachelor(?:['’]?s)?|b\.?(?:a|sc?)",
    r"master(?:['’]?s|(?=\s+(?:degree|of|in)\b))|(?:advanced|(?:post)?graduate) degree|"
    r"m\.?(?:a|sc?|b\.?a)(?!\s+(?:office|excel|sql)\b)",
    r"ph\.?d|doctorate|doctoral degree",
)
_DEGREE = re.compile(r"\b(?:" + "|".join(f"({p})" for p in _DEGREES) + r")\b", re.I)
_CREDENTIAL = re.compile(r"\b(?:licen[cs](?:e|ed|ure)|certification|CPA|CFA|PMP|RN)\b", re.I)
_YEAR_WORDS = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen twenty"
).split()
_NUMBER = rf"(?:\d{{1,2}}(?:\.\d+)?|{'|'.join(_YEAR_WORDS)})"
_REQUIRED_EXPERIENCE_LABEL = re.compile(r"^(?:(?:minimum|required)\s+experience|experience\s+required|required)\s*:", re.I)
_EXPERIENCE_MINIMUM = re.compile(
    r"^(?:(?:required(?: experience)?|(?:minimum )?(?:qualifications?|requirements?|experience(?: required)?))\s*:\s*)?"
    r"(?:(?:(?:you|candidates?|applicants?)\s+)?(?:must\s+have|have)|(?:this (?:role|position) )?requires?)?\s*"
    rf"(?:(?:an?\s+)?(?:{'|'.join(_DEGREES)})\b[^;\n]*?\b(?:and|with|plus)\s+)?"
    r"(?:(?:at least|(?:a )?minimum(?: of)?|(?P<exclusive>more than|over))\s+|extensive\s*\()?"
    r"(?:(?:≥|>=)\s*)?"
    rf"(?P<years>{_NUMBER})(?:\s*\+|\s*(?:[-–—]|to)\s*{_NUMBER}|\s+or more)?\s+(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_TENURE_CONTEXT = re.compile(
    r"\b(?:experience|working|building|leading|managing|developing|designing|using|in|required)\b", re.I,
)
_TENURE_CLAUSES = re.compile(
    r";|(?<=[.!?])\s+(?=(?:\d|preferred\b|required\b|must\b|you\b))|"
    r",\s*(?=(?:(?:ideally|preferably)\s+)?\d)|\s+[-–—]\s+(?=you (?:must )?have\b)", re.I,
)
_OPTIONAL_EXPERIENCE = re.compile(
    r"\b(?:optional|prefer(?:red|ably)|desirable|nice to have|is a (?:plus|bonus)|or (?:an? )?equivalent)\b",
    re.IGNORECASE,
)
# Some listings state a separate, longer experience route for applicants
# without a bachelor's degree. It isn't the minimum on the degree route.
_WITHOUT_DEGREE = re.compile(
    r"\b(?:in lieu of|instead of|as (?:an? )?(?:substitute|alternative) (?:for|to)|"
    r"(?:for |if )?(?:those|applicants?|candidates?) without) "
    r"(?:(?:an?|the) )?(?:(?:bachelor['’]?s|four[- ]year|college) )?degree\b",
    re.I,
)
_ALTERNATE_TENURE = re.compile(
    rf"\s+or\s+(?=(?:an?\s+)?(?:{'|'.join(_DEGREES)}|(?:at least |minimum of |≥\s*)?{_NUMBER}\b|"
    r"equivalent|proven track record)\b)", re.I,
)


def degree_levels(text: str) -> set[int]:
    # A state abbreviation in a work or school address is not an academic credential.
    text = re.sub(r",\s*(?:MA|MS)\b(?!\s+(?:in|or)\b)", "", text)
    return {m.lastindex for m in _DEGREE.finditer(text) if m.lastindex}


def degree_requirement(text: str) -> int | None:
    start = re.sub(r"^(?:(?:you (?:have|hold|possess)|an?|completed|minimum|earned|education:?)\s+)*", "", text, flags=re.I)
    if _DEGREE.match(start) or re.search(r"\b(?:degree|must (?:have|hold|possess)|required|requires?|mandatory)\b", text, re.I):
        return min(degree_levels(text), default=None)
    return None


def operations_research_title(title: str) -> bool:
    return bool(re.search(r"\boperations? research (?:scientist|analyst)\b", words(title)))


def role_description(description: str) -> str:
    """Extract the parts most likely to contain duties and qualifications."""
    role = _ROLE_HEADING.search(description)
    content = description[role.start():] if role else description
    end = _END_HEADING.search(content)
    if end:
        content = content[:end.start()]
    return content


def normalized_duties(description: str) -> tuple[str, ...]:
    excerpt = role_description(description).encode("utf-8")[:5500].decode("utf-8", errors="ignore")
    lines = re.split(r"\n|(?<=[.!?])\s+", excerpt)
    return tuple(f" {words(line)} " for line in lines if _DUTY.search(line))


def evidence_sentences(role: str) -> list[str]:
    sentences = [
        part.strip()
        for part in re.split(r"\n|(?<=[.!?])\s+", role)
        if part.strip() and not _BOILERPLATE.search(part)
    ]
    sentences = [line for part in sentences if (line := _criterion(part))]
    specific = [part for part in sentences if _DUTY.search(part) or _QUALIFICATION.search(part) or _ACTION.match(part)]
    return specific or sentences


def _tenure_floor(clause: str, degree: int | None) -> tuple[float, bool] | None:
    """A degree-dependent route can establish a floor only if every alternative gives one."""
    # Split only after an actual tenure clause. Fields and methods can contain "or".
    routes = []
    start = 0
    for split in _ALTERNATE_TENURE.finditer(clause):
        if re.search(r"\b(?:years?|yrs?)\b", clause[start:split.start()], re.I):
            routes.append(clause[start:split.start()])
            start = split.end()
    routes.append(clause[start:])
    minima = []
    for route in routes:
        match = _EXPERIENCE_MINIMUM.match(route.strip(" \t\r\n-*•#").replace("**", ""))
        if not match:
            return None
        if degree is not None and len(routes) > 1 and min(degree_levels(route), default=0) > degree:
            continue
        number = match["years"].lower()
        years = _YEAR_WORDS.index(number) if number in _YEAR_WORDS else float(number)
        minima.append((years, match["exclusive"] is not None))
    return min(minima, default=None)


def _joined_lines(role: str) -> list[str]:
    # Keep multiline alternatives together, preserving the original posting text for evidence.
    lines = []
    for line in role.splitlines(keepends=True):
        text = _clean(line.strip())
        if lines and (not text or re.match(r"or\b", text, re.I) or re.search(r"\bor\s*$", lines[-1], re.I)):
            lines[-1] += line
        elif text:
            lines.append(line)
    return lines


def experience_requirements(role: str, *, above: float | None = None, degree: int | None = None):
    """Yield all mandatory floors, including specializations shorter than the overall minimum."""
    optional_section = False
    in_requirements = False
    for line in _joined_lines(role):
        text = _clean(line.strip())
        heading = text.rstrip(": ").strip("* ")
        if _PREFERRED_HEADING.fullmatch(heading) or _AFTER_QUALIFICATIONS.match(heading):
            optional_section = True
        elif _REQUIRED_HEADING.fullmatch(heading):
            optional_section = False
            in_requirements = True
        elif _ROLE_HEADING.fullmatch(heading):
            optional_section = in_requirements = False
        if optional_section and not _REQUIRED_EXPERIENCE_LABEL.match(text):
            continue
        # An alternative without a quantified requirement cannot establish a hard floor.
        for clause in _TENURE_CLAUSES.split(text):
            clause = clause.strip()
            # "3 years in analytics, preferably in retail" still has a firm three-year minimum.
            clause = re.split(r",\s+preferably (?:in|with|at|for)\b", clause, flags=re.I)[0]
            if _OPTIONAL_EXPERIENCE.search(clause) or not (in_requirements or _TENURE_CONTEXT.search(clause)):
                continue
            if (degree is None or degree >= 1) and _WITHOUT_DEGREE.search(clause):
                continue
            floor = _tenure_floor(clause, degree)
            if floor is None:
                continue
            years, exclusive = floor
            if above is not None and (years < above or (years == above and not exclusive)):
                continue
            yield years, clause


def experience_requirement(role: str, *, above: float | None = None) -> tuple[float, str] | None:
    return max(experience_requirements(role, above=above), key=lambda item: item[0], default=None)


def experience_minimum(role: str) -> float | None:
    requirement = experience_requirement(role)
    return requirement[0] if requirement else None


def exceeds_experience_limit(description: str, ceiling: float, scored_minimum: float | None = None) -> bool:
    if scored_minimum is not None and scored_minimum > ceiling:
        return True
    return experience_requirement(description, above=ceiling) is not None


def qualification_inputs(role: str) -> tuple[list[str], str]:
    """Keep substantive duties and mandatory qualifications across section order and formatting."""
    mode, required, duties = "duties", [], []
    for part in _joined_lines(role):
        line = _clean(part)
        if _REQUIRED_HEADING.fullmatch(line):
            mode = "required"
        elif _PREFERRED_HEADING.fullmatch(line) or _AFTER_QUALIFICATIONS.match(line) or _END_HEADING.match(line):
            mode = "skip"
        elif _ROLE_HEADING.fullmatch(line):
            mode = "duties"
        elif mode != "skip":
            # Preserve the mandatory side of lines like "BS required, MS preferred".
            parts = (part for duty in candidate_parts(line) for segment in _criterion_parts(duty)
                     for part in re.split(r"[,;]\s+(?=[^,;]*\b(?:preferred|required|optional)\b)", segment, flags=re.I))
            for part in parts:
                value = _criterion(part)
                if not value or _OPTIONAL_CRITERION.search(value):
                    continue
                explicit = re.search(r"\b(?:must (?:have|hold|possess)|required|requires?|mandatory|"
                                     r"graduation date (?:of|in)|must graduate in|you need (?:real )?experience)\b", value, re.I)
                if not explicit and mode == "duties" and not _ACTION.match(value):
                    explicit = (re.search(r"\b(?:years?|yrs?)\b", value, re.I) and experience_requirement(value)) or (
                        _DEGREE.match(value) and re.search(r"\b(?:degree|ph\.?d|master['’]?s)\b", value, re.I))
                (required if mode == "required" or explicit else duties).append(value)
    return required, "\n".join(duties)


_ACTION = re.compile(r"^(?:proactively |independently )?(?:implement|ensure|create|monitor|deploy|maintain|"
                     r"develop|troubleshoot|automate|support|build|collaborate|conduct|perform|analy[sz]e|"
                     r"deliver|test|evaluate|lead|provide|design|utilize|manage|optimize|research|forecast|"
                     r"serve|understand|own|partner|recommend|assess|integrate|operate)(?:s|es)?\b", re.I)


def _clean(line):
    return line.strip(" \t\r\n-*#•·▪●◦–—")


def _criterion(raw):
    line = _clean(raw)
    if (not line or line.endswith(":") or _REQUIRED_HEADING.fullmatch(line) or _PREFERRED_HEADING.fullmatch(line)
            or _ROLE_HEADING.fullmatch(line) or _END_HEADING.match(line) or _BOILERPLATE.search(line)
            or administrative_criterion(line) or _NEGATED.search(line) or _PROMOTIONAL.match(line)
            or re.match(r"(?:the |our )?ideal candidate (?:will |combines|is )", line, re.I)):
        return ""
    if _DEGREE.search(line) or _CREDENTIAL.search(line):
        return line
    if len(words(line).split()) < 3 and not _ACTION.match(line) and not _QUALIFICATION.search(line):
        return ""
    # Short labels can also be followed by a substantive clause on the same line.
    label, colon, clause = line.partition(":")
    if colon and len(label.split()) <= 10 and len(clause.split()) >= 4:
        return clause.strip()
    if not _ACTION.match(line) and not re.search(r"[.!?]$|\b(?:degree|experience|proficiency|knowledge|ability|strong|years?|expertise|skills in)\b", line, re.I):
        if all(w[:1].isupper() or w.lower() in {"and","for","of","the","in","or","with","&","–"} for w in line.split()):
            return ""
    return line


# Select across distinct material competencies before filling spare capacity with other requirements.
_COMPETENCIES = (_DEGREE, _CREDENTIAL) + tuple(re.compile(pattern, re.I) for pattern in (
    r"\b(?:years?|yrs?)\b",
    r"\b(?:production|deployment|deploy(?:ed|ing)?|serving|operationaliz\w*|release management)\b",
    r"\b(?:infrastructure|monitor(?:s|ing)?|troubleshoot\w*|on.call|scalab\w*)\b",
    r"\b(?:reinforcement learning|RL environments?|fine.?tuning|distributed training|large.scale training)\b",
    r"\b(?:experiment\w*|causal|forecast\w*|optimization|econometrics|statistical|model evaluat\w*|evaluat\w*|explainability)\b",
    r"\b(?:own(?:ership)?|lead(?:ership)?|manage a team|cross.functional|enterprise|stakeholders?)\b",
    r"\b(?:domain|regulatory|clinical|organizational psychology|organizational behavior|people research)\b",
    r"\b(?:SQL|Python|Tableau|Power BI|software engineering|model development|programming|data pipelines?)\b",
))
_GENERIC = re.compile(
    r"^(?:strong |excellent |good )?(?:communication|interpersonal|teamwork|time management)\b|"
    r"^(?:(?:strong|excellent|good|demonstrated) )?(?:analytical|problem.solving|critical.thinking)"
    r"(?: and (?:analytical|problem.solving|critical.thinking))? (?:skills|abilities)[.!]?$|"
    r"^(?:a )?(?:self.starter|team player)(?: with (?:good|excellent) communication skills)?[.!]?$", re.I,
)


def material_criteria(required, duties, limit=6):
    activities = evidence_sentences(duties)
    items = list(dict.fromkeys([*required, *activities]))
    groups = {line: {i for i, pattern in enumerate(_COMPETENCIES) if pattern.search(line)} for line in items}
    selected = []
    covered = set()
    # Preserve each materially distinct mandatory statement while considering central work omitted by that list.
    for i, pattern in enumerate(_COMPETENCIES):
        if i in covered or len(selected) >= limit:
            continue
        options = [line for line in items if i in groups[line] and not _GENERIC.match(line)]
        if options:
            line = max(options, key=lambda text: (text in required, len(pattern.findall(text))))
            selected.append(line)
            covered.update(groups[line])
    for line in required or activities:
        if line not in selected and not _GENERIC.match(line) and len(selected) < limit:
            selected.append(line)
    ordered = [line for line in items if line in selected]
    return ordered, [line for line in items if line not in selected and not _GENERIC.match(line)]


def work_ceiling(duties):
    lines = evidence_sentences(duties)
    ops = re.compile(r"\b(?:model serving|inferenc(?:e|ing)|infrastructure|troubleshoot\w*|production|CI/CD|deploy\w*|budgeting|sales planning|routine report\w*|dashboard maintenance)\b", re.I)
    quantitative = re.compile(r"\b(?:design|conduct|build|run|estimate|develop|train|fit|evaluate|compare|perform|analy[sz]e)\w*\b.{0,70}\b(?:experiments?|causal effects?|statistical models?|forecasts?|forecasting models?|optimization models?|model quality|predictive models?|scenarios?|scenario modeling)\b", re.I)
    if sum(bool(ops.search(line)) for line in lines) >= max(2, len(lines) / 3) and not any(quantitative.search(line) for line in lines):
        return 6
    return 10


def matches_duties(duties: tuple[str, ...], terms: tuple[str, ...]) -> bool:
    return sum(any(f" {term} " in duty for duty in duties) for term in terms) >= 2
