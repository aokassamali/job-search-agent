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
    r"(?im)^[ \t]*(?:preferred(?: qualifications| experience| skills)?|nice[ -]to[ -]haves?|"
    r"strong candidates may also have experience with)\s*:?\s*$",
)
_REQUIRED_HEADING = re.compile(
    r"(?im)^[ \t]*(?:(?:minimum |required |basic )?qualifications|(?:minimum |job )?requirements|must[ -]haves?|"
    r"what you(?:['’]ll| will) (?:bring|need)|you may be a good fit if(?: you)?)\s*:?\s*$",
)
_AFTER_QUALIFICATIONS = re.compile(
    r"(?im)^[ \t]*(?:representative projects|about (?:us|the company)|"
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
_EXPERIENCE_MINIMUM = re.compile(
    r"^(?:required\s*:\s*)?(?:(?:you\s+)?(?:must\s+have|have)\s+)?"
    r"(?:(?:at least|(?:a )?minimum (?:of )?)\s*)?"
    r"(?P<years>[1-9]\d?)(?:\s*\+|\s*[-–—]\s*\d{1,2}|\s+to\s+\d{1,2})?\s+years?\b"
    r"[^.;\n]*\b(?:experience|working|building|leading|managing)\b", re.IGNORECASE,
)
_OPTIONAL_EXPERIENCE = re.compile(
    r"\b(?:optional|prefer(?:red|ably)|desirable|nice to have|is a (?:plus|bonus)|or (?:an? )?equivalent)\b",
    re.IGNORECASE,
)
_ALTERNATE_TENURE = re.compile(r"\bor\b.*(?:\d+\+?\s+years?|master.?s|bachelor.?s|ph\.?d|equivalent)\b", re.I)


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


def experience_requirement(role: str) -> tuple[int, str] | None:
    """Find an explicit, mandatory minimum and keep the posting text that establishes it."""
    minimum = None
    optional_section = False
    lines = [text for line in role.splitlines() if (text := line.strip(" \t-•"))]
    for index, text in enumerate(lines):
        if _PREFERRED_HEADING.fullmatch(text) or _AFTER_QUALIFICATIONS.match(text):
            optional_section = True
        elif _REQUIRED_HEADING.fullmatch(text) or _ROLE_HEADING.fullmatch(text):
            optional_section = False
        if optional_section:
            continue
        # Ignore optional or alternative qualification routes; a single route cannot establish a hard floor.
        for clause in text.split(";"):
            clause = clause.strip()
            match = _EXPERIENCE_MINIMUM.match(clause)
            if not match or _OPTIONAL_EXPERIENCE.search(clause):
                continue
            next_line = lines[index + 1] if index + 1 < len(lines) else ""
            if _ALTERNATE_TENURE.search(clause) or _ALTERNATE_TENURE.match(next_line):
                continue
            years = int(match["years"])
            if minimum is None or years > minimum[0]:
                minimum = years, clause
    return minimum


def experience_minimum(role: str) -> int | None:
    requirement = experience_requirement(role)
    return requirement[0] if requirement else None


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
