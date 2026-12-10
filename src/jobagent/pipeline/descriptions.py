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
    r"(?im)^[ \t]*(?:preferred (?:qualifications|experience|skills)|nice to haves?|"
    r"strong candidates may also have experience with)\s*:?\s*$",
)
_REQUIRED_HEADING = re.compile(
    r"(?im)^[ \t]*(?:(?:minimum |required |basic )?qualifications|(?:minimum |job )?requirements|"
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
    r"(?im)^[ \t]*(?:[-•][ \t]*)?(?:have[ \t]+)?"
    r"(?:(?:at least|(?:a )?minimum of)[ \t]+)?"
    r"(?P<years>[1-9]\d?)(?:\+|[-–]\d{1,2})?[ \t]+years?\b[^\n.]*\bexperience\b",
)
_OPTIONAL_EXPERIENCE = re.compile(r"\b(?:preferred|desirable|is a plus|or equivalent)\b", re.IGNORECASE)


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


def experience_minimum(role: str) -> int | None:
    preferred = _PREFERRED_HEADING.search(role)
    required = role[:preferred.start()] if preferred else role
    return min(
        (
            int(match["years"])
            for match in _EXPERIENCE_MINIMUM.finditer(required)
            if not _OPTIONAL_EXPERIENCE.search(required[match.start():].split("\n", 1)[0])
        ),
        default=None,
    )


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
    return [line for line in criteria if line and not _OPTIONAL_CRITERION.search(line)], role[:required.start()]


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
