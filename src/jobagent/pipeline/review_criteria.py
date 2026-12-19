"""High-precision eligibility for blind questions, independent of production scoring."""

import re

from jobagent.pipeline import descriptions as jd
from jobagent.pipeline.titles import words


# Section order varies. Inspect sentences even after pay and benefits, without
# accepting everything that happens to follow a qualifications heading.
_BOUNDARY = re.compile(
    r"\n+|[•▪●◦]|\s+[*–—-]\s+(?=[A-Z0-9])|"
    r"(?<=[.!?])(?<!\b[A-Za-z]\.)(?<!\bPhD\.)(?<!\betc\.)\s+(?!or\b|and\b)")
_METADATA = re.compile(
    r"^(?:(?:job|position|role) (?:title|id|code|type|number)|location|department|schedule|"
    r"(?:the |our )?(?:annual |base |estimated |target |total |starting )*(?:pay|salary|compensation|benefits?|perks?)"
    r"|(?:in addition to|along with) (?:your |the )?pay|join us|(?:please )?apply (?:now|today|for|online|by|here|via|at|through)|learn more|"
    r"(?:build|grow|develop|advance) (?:a |your )?(?:career|future)|submit (?:a|an|your) (?:application|resume|résumé)|"
    r"what we offer|your rewards|this (?:position|role|job) (?:is|will be) (?:based|located|hybrid|remote))\b|"
    r"(?:[$£€]\s*\d[\d,.]*\s*[kK]?\s*(?:-|–|—|to\b)|\b(?:USD|CAD)\s*[\d,]+|"
    r"\b(?:salary|pay|compensation) (?:is based|is determined|varies|depends|will vary)|"
    r"\b(?:eligib\w* (?:team members|employees|for benefits)|health benefits|paid time off|paid parental leave|"
    r"401\s*\(k\)|dental (?:and |or )?vision|tuition reimbursement|equal employment|"
    r"benefits package|employment opportunity|applicants with disabilities|work arrangement|your family|"
    r"(?:work|employment) authori[sz]ation|authori[sz](?:ation|ed) to work|visa sponsorship|"
    r"employee discount|pre.employment screening)\b|https?://)", re.I)
# "Lead" or "Research" can also introduce a job title.
_ROLE_NAME = re.compile(
    r"^(?:lead|research|design|support|product|business|operations|data|staff|senior|principal|machine learning)"
    r"(?:[ -][\w&/]+){0,4} (?:scientist|engineer|analyst|researcher|manager|director|designer|specialist|associate)\b",
    re.I)
_QUALIFICATION = re.compile(
    r"^(?:(?:you |candidates? )?(?:must |should )?(?:have |bring |possess |demonstrate )?)"
    r"(?:(?:a|an|demonstrated|proven|strong|working|advanced|deep|practical|prior|professional|hands-on|"
    r"solid|extensive|relevant|technical|excellent|good|expert|significant|direct|successful|minimum) )*"
    r"(?:experience (?:in|with|on|of|using|\w+ing)|track record of|expertise (?:in|with)|background in|knowledge of|"
    r"familiarity with|proficien(?:cy|t) (?:in|with)|ability to|understanding of|skills in|"
    r"(?:active |current )?(?:security clearance|CPA|CFA|PMP))\b|"
    r"\b(?:must (?:have|possess|hold)|experience (?:with|using|in|building|leading|developing)|"
    r"(?:experience|license|certification|clearance) (?:is )?required|degree in)\b", re.I)
_ACTION = re.compile(
    r"^(?:you(?: will|['’]ll) )?(?:deploy|apply|mentor|validate|synthesize|drive|develop|translate|test|"
    r"establish|execute|debug|automate|maintain|collaborate|build|optimize|present|analyze|research)\b", re.I)
_TOPIC = re.compile(
    r"\b(?:sql|python|tableau|power bi|spark|pytorch|excel|data science|analytics|machine learning|"
    r"models?|modeling|predict\w*|metrics|pipelines?|statistic\w*|experiments?|experimentation|"
    r"forecast\w*|optimization|causal|pricing|revenue|production|deploy\w*|a/b test\w*)\b", re.I)
_REQUIRED = re.compile(r"^(?:about you|who you are|your qualifications|what you bring to the team|"
                       r"skills required|what we need from you|what you have)$", re.I)
_DUTIES = re.compile(r"^(?:your impact|your responsibilities|key duties|what you'll own|in this role|"
                     r"what you will work on|day to day|the opportunity)$", re.I)


def _heading(line):
    text = line.strip(" *#:\t")
    if jd._REQUIRED_HEADING.fullmatch(text) or _REQUIRED.fullmatch(text):
        return "required"
    if jd._ROLE_HEADING.fullmatch(text) or _DUTIES.fullmatch(text):
        return "duty"
    if jd._PREFERRED_HEADING.fullmatch(text):
        return "optional"
    if jd._END_HEADING.match(text) or jd._AFTER_QUALIFICATIONS.match(text):
        return "other"


def classify(line, title="", section="other"):
    """Require affirmative evidence of a skill, credential, tenure or candidate action."""
    if not 12 <= len(line) <= 650 or _METADATA.search(line) or _ROLE_NAME.match(line):
        return
    if not jd._criterion(line) or jd._GENERIC.match(line) or jd._OPTIONAL_CRITERION.search(line):
        return
    normalized = words(line)
    if title and (normalized+" ").startswith(words(title)+" "):
        return
    duty = jd._DUTY.search(line) or jd._ACTION.match(line) or _ACTION.match(line)
    if duty and len(normalized.split()) >= 4:
        return "duty"
    if _QUALIFICATION.search(line) or jd._EXPERIENCE_MINIMUM.match(line) or jd.degree_requirement(line):
        return "required"
    if section == "required" and _TOPIC.search(line) and re.search(
            r"\b(?:proficiency|skills?|experience|expertise|knowledge|fluen\w*|required)\b", line, re.I):
        return "required"


def candidates(text, title=""):
    """Scan the complete posting for short verbatim checks, retaining useful distinctions."""
    body = " ".join(text.split())
    section = "other"
    seen = set()
    required, duties = [], []
    for segment in _BOUNDARY.split(text):
        line = jd._clean(" ".join(segment.split()))
        if not line:
            continue
        label, colon, rest = line.partition(":")
        heading = _heading(label if colon else line)
        if heading:
            section = heading
            if not colon or not rest.strip():
                continue
            line = jd._clean(rest)
        if section == "optional" or _METADATA.search(line):
            continue
        for piece in jd.candidate_parts(line):
            quote = jd._criterion(piece)
            if not quote or quote not in body:
                continue
            kind = classify(quote, title, section)
            if not kind or words(quote) in seen:
                continue
            seen.add(words(quote))
            (required if kind == "required" else duties).append((quote, kind))

    # Prefer specific work over generic introductions. Preserve source order on ties.
    def priority(item):
        q = item[0]
        return (bool(jd._EXPERIENCE_MINIMUM.match(q)), bool(_TOPIC.search(q)),
                bool(jd.degree_requirement(q)))

    required.sort(key=priority, reverse=True)
    duties.sort(key=priority, reverse=True)
    return required[:2] + duties + required[2:]
