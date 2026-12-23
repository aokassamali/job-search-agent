"""Shared, local section boundaries for reading and annotating a frozen posting."""

from dataclasses import dataclass
import re

from jobagent.pipeline import descriptions as jd


@dataclass(frozen=True)
class Section:
    kind: str
    heading: str
    lines: tuple[str, ...]


_REQUIRED = re.compile(
    r"about you|who you are|your qualifications|what you bring to the team|what we need from you|"
    r"what you have|skills required|(?:skills|education) (?:and|&) experience|"
    r"(?:basic|key|essential|required|position|technical|candidate) requirements|"
    r"(?:minimum |required )?qualifications (?:and|&) (?:skills|experience)|"
    r"what (?:it takes|makes you a great fit)|what we are looking for|you should have", re.I)
_PREFERRED = re.compile(
    r"(?:preferred|desired|additional) (?:requirements|qualifications and experience)|"
    r"preferred skills and experience|(?:it['’]s )?a plus if you|bonus points if(?: you)?|"
    r"what sets you apart|even better if(?: you)?|good to have|extra credit", re.I)
_DUTIES = re.compile(
    r"your impact|your responsibilities|key duties|what you['’]ll own|in this role|"
    r"what you will work on|day to day|the opportunity|duties|the work|"
    r"(?:core|primary|essential|job|main) responsibilities|duties and responsibilities|"
    r"what you(?:['’]ll| will) (?:work on|accomplish)|how you['’]ll make an impact", re.I)
_OTHER = re.compile(
    r"about (?:us|the (?:team|company)|our company)|who we are|what we offer|why join us|"
    r"job description|overview|additional (?:information|job details)|how to apply|"
    r"interview process|location|benefits(?: and perks)?|perks|pay range|salary range|"
    r"(?:salary|compensation) (?:&|and) benefits|equal (?:employment )?opportunity(?: statement)?", re.I)

# Some feed adapters return one paragraph with section titles embedded in it.
# Split only recognizable labels. Never turn an ordinary "experience with ..." into a heading.
_INLINE = re.compile(
    r"(?<!\S)(?P<label>(?i:(?:basic |minimum |required |preferred |desired )?qualifications|"
    r"(?:minimum |job |preferred )?requirements|(?:key |your )?responsibilities|"
    r"what you(?:['’]ll| will) (?:do|bring|need)|what you bring|what we['’]re looking for|"
    r"about you|who you are|nice[ -]to[ -]haves?|required skills|preferred skills|"
    r"(?:education|skills) (?:&|and) experience|what we offer|about us|benefits|"
    r"(?:salary|compensation) (?:&|and) benefits|how to apply))"
    r"(?=\s*:|\s+[•▪●◦]|\s+[-*]\s+|\s+(?:[A-Z]|\d))")
_BREAK = re.compile(r"\n+|[•▪●◦]|\s+[–—*-]\s+(?=[A-Z0-9])")


def _heading(label):
    if jd._PREFERRED_HEADING.fullmatch(label) or _PREFERRED.fullmatch(label):
        return "preferred"
    if jd.required_heading(label) or _REQUIRED.fullmatch(label):
        return "required"
    if jd._ROLE_HEADING.fullmatch(label) or _DUTIES.fullmatch(label):
        return "duty"
    if (_OTHER.fullmatch(label) or jd._END_HEADING.fullmatch(label)
            or jd._AFTER_QUALIFICATIONS.fullmatch(label)):
        return "other"


def _segments(text):
    for row in _BREAK.split("\n".join(jd.section_lines(text))):
        row = jd._clean(" ".join(row.split()))
        if jd.required_label(row):
            yield row.strip(" \t:*_")
            continue
        if jd.required_label(row.partition(":")[0]):
            # Don't split off "Qualifications" from a longer inline skills label.
            yield row
            continue
        start = 0
        for match in _INLINE.finditer(row):
            if jd.required_label(match["label"]):
                continue
            prefix = row[:match.start()].rstrip()
            # In prose, e.g. "your qualifications include ...", require a real break.
            if prefix and prefix[-1] not in ".!?:;*" and not (
                    row[match.end():].lstrip().startswith(":") and match["label"][0].isupper()):
                continue
            if match.start() > start:
                yield row[start:match.start()]
            start = match.end()
            yield match["label"]
            if row[start:].lstrip().startswith(":"):
                start = row.index(":", start) + 1
        yield row[start:]


def sections(text):
    """Keep every section in reading order, including material unsuitable for a check."""
    kind, heading, lines = "other", "", []
    for segment in _segments(text):
        line = jd._clean(segment)
        if not line:
            continue
        label, colon, rest = line.partition(":")
        label = jd._clean(label)
        category = _heading(label) if len(label) <= 140 else None
        if rest.strip() and jd.required_label(label):
            category = None
        # Unrecognized headings end the prior section. Keep inline labels like
        # "Education: Bachelor's degree" as part of the qualification itself.
        if not category and len(label) <= 90 and (
                (colon and not rest.strip()) or (not colon and line.isupper() and len(line.split()) >= 2)):
            category = "other"
        if category:
            if lines or heading:
                yield Section(kind, heading, tuple(lines))
            kind, heading, lines = category, label, []
            line = jd._clean(rest)
        if line:
            lines.append(line)
    if lines or heading:
        yield Section(kind, heading, tuple(lines))
