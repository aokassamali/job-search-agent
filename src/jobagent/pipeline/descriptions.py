import re

from jobagent.pipeline.titles import words


_ROLE_HEADING = re.compile(
    r"(?im)^(?:about (?:the|this) (?:role|job)|the role|role overview|(?:key )?responsibilities|"
    r"what you(?:['’]ll| will) do|job (?:duties|summary))\s*:?\s*$",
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
    r"(?im)^[ \t]*(?:preferred(?: qualifications| experience| skills)?|nice[ -]to[ -]haves?|bonus(?: points| qualifications| skills)?|"
    r"strong candidates may also have experience with)\s*:?\s*$",
)
_REQUIRED_HEADING = re.compile(
    r"(?im)^[ \t]*(?:(?:minimum |required |basic )?qualifications|(?:minimum |job )?requirements|(?:required )?experience(?: required)?|must[ -]haves?|"
    r"what you(?:['’]ll| will) (?:bring|need)|you may be a good fit if(?: you)?)\s*:?\s*$",
)
_AFTER_QUALIFICATIONS = re.compile(
    r"(?im)^[ \t]*(?:representative projects|about (?:us|the company)|who we are|our history|"
    r"(?:estimated )?(?:annual )?(?:salary|compensation)(?: range)?)\b",
)
_OPTIONAL_CRITERION = re.compile(
    r"^(?:preferred|optional|bonus)\b|\b(?:preferred|desirable|is a (?:plus|bonus))\s*[.!]?$",
    re.IGNORECASE,
)
_DOCTORATE = r"(?:ph\.?d\.?|doctorate|doctoral degree)"
_DOCTORATE_REQUIREMENT = re.compile(
    rf"^(?:(?:an?|completed|required|must have|must hold)\s+)*{_DOCTORATE}\b", re.IGNORECASE,
)
_DEGREE_ALTERNATIVE = re.compile(
    r"\b(?:equivalent|preferred|desirable|a plus|or (?:an? )?(?:master|bachelor|m\.?s\b|b\.?s\b|experience))",
    re.IGNORECASE,
)
_YEAR_WORDS = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen twenty"
).split()
_NUMBER = rf"(?:\d{{1,2}}(?:\.\d+)?|{'|'.join(_YEAR_WORDS)})"
_REQUIRED_EXPERIENCE_LABEL = re.compile(r"^(?:(?:minimum|required)\s+experience|experience\s+required|required)\s*:", re.I)
_EXPERIENCE_MINIMUM = re.compile(
    r"^(?:(?:required(?: experience)?|(?:minimum )?(?:qualifications?|requirements?|experience(?: required)?))\s*:\s*)?"
    r"(?:(?:(?:you|candidates?|applicants?)\s+)?(?:must\s+have|have)|(?:this (?:role|position) )?requires?)?\s*"
    r"(?:(?:a\s+)?(?:bachelor['’]?s?|master['’]?s?)\b[^.;\n]*?\b(?:and|with|plus)\s+)?"
    r"(?:(?:at least|(?:a )?minimum(?: of)?|(?P<exclusive>more than|over))\s+|extensive\s*\()?"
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
_ALTERNATE_TENURE = re.compile(
    rf"\bor\b.*(?:{_NUMBER}\s*\+?\s+(?:years?|yrs?)|master.?s|bachelor.?s|ph\.?d|equivalent|proven track record)\b",
    re.I | re.S,
)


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
    specific = [part for part in sentences if _DUTY.search(part) or _QUALIFICATION.search(part)]
    return specific or sentences


def _tenure_floor(clause: str) -> tuple[float, bool] | None:
    """A degree-dependent route can establish a floor only if every alternative gives one."""
    routes = re.split(r"\s+or\s+(?!more\b)", clause, flags=re.I) if _ALTERNATE_TENURE.search(clause) else [clause]
    minima = []
    for route in routes:
        match = _EXPERIENCE_MINIMUM.match(route.strip(" \t\r\n-*•#").replace("**", ""))
        if not match:
            return None
        number = match["years"].lower()
        years = _YEAR_WORDS.index(number) if number in _YEAR_WORDS else float(number)
        minima.append((years, match["exclusive"] is not None))
    return min(minima)


def experience_requirement(role: str, *, above: float | None = None) -> tuple[float, str] | None:
    """Find an explicit, mandatory minimum and keep the posting text that establishes it."""
    minimum = None
    optional_section = False
    in_requirements = False
    # Keep multiline alternatives together, preserving the original posting text for evidence.
    lines = []
    for line in role.splitlines(keepends=True):
        text = line.strip(" \r\n\t-•#*")
        if lines and (not text or re.match(r"or\b", text, re.I) or re.search(r"\bor\s*$", lines[-1], re.I)):
            lines[-1] += line
        elif text:
            lines.append(line)
    for line in lines:
        text = line.strip(" \r\n\t-•#*")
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
            if _OPTIONAL_EXPERIENCE.search(clause) or not (in_requirements or _TENURE_CONTEXT.search(clause)):
                continue
            floor = _tenure_floor(clause)
            if floor is None:
                continue
            years, exclusive = floor
            if above is not None and (years < above or (years == above and not exclusive)):
                continue
            if minimum is None or years > minimum[0]:
                minimum = years, clause
    return minimum


def experience_minimum(role: str) -> float | None:
    requirement = experience_requirement(role)
    return requirement[0] if requirement else None


def exceeds_experience_limit(description: str, ceiling: float, scored_minimum: float | None = None) -> bool:
    if scored_minimum is not None and scored_minimum > ceiling:
        return True
    return experience_requirement(description, above=ceiling) is not None


def qualification_inputs(role: str) -> tuple[list[str], str]:
    """Return explicit qualifications and the role text that precedes qualifications and preferences."""
    required = _REQUIRED_HEADING.search(role)
    preferred = _PREFERRED_HEADING.search(role)
    if required is None:
        return [], role[:preferred.start()] if preferred else role
    section = role[required.end():]
    ends = (_PREFERRED_HEADING.search(section), _AFTER_QUALIFICATIONS.search(section))
    section = section[:min((end.start() for end in ends if end), default=len(section))]
    criteria = [line.strip(" \t-•") for line in section.splitlines()]
    return [
        line for line in criteria if line and not _OPTIONAL_CRITERION.search(line) and not _REQUIRED_HEADING.fullmatch(line)
    ], role[:required.start()]


def doctorate_requirement(required: list[str]) -> str | None:
    return next((
        line for line in required
        if _DOCTORATE_REQUIREMENT.match(line) and not _DEGREE_ALTERNATIVE.search(line)
    ), None)


def documents_doctorate(fact: str) -> bool:
    return bool(re.search(
        rf"\b{_DOCTORATE}\b(?!\.?\s+(?:student|candidate|program|in progress)\b)", fact, re.IGNORECASE,
    ))


def matches_duties(duties: tuple[str, ...], terms: tuple[str, ...]) -> bool:
    return sum(any(f" {term} " in duty for duty in duties) for term in terms) >= 2
