"""Shared recruiter evidence for posting notices and contact selection."""
import re

from jobagent.pipeline.descriptions import _SENTENCE, _clean
from jobagent.pipeline.gaps import posting_quote


_AGENCY = re.compile(
    r"\b(?:staffing|recruitment|recruiting|recruiters|resourcing)(?: (?:agency|group|services|solutions|partners))?"
    r"(?:,? (?:inc|llc|ltd|corp)\.?)?$", re.I,
)
_AGENCY_DESCRIPTION = re.compile(
    r"(?:an?|the) (?:(?!(?:of|for|with|to|by) )[\w-]{1,32} ){0,5}"
    r"(?:recruitment|recruiting|staffing|executive search) (?:agency|firm|company|consultancy)\b"
)
_EMPLOYER = r"an? (?:[\w-]{1,32} ){0,5}(?:company|firm|startup|organization|business)"
_ASIDE = r"(?:, [^,.!?]{1,80},)?"
# Require a role or an invitation to join when a consulting project could fit the wording.
_CANDIDATE = r"an? (?:[\w-]{1,32} ){0,5}(?:analyst|scientist|engineer|developer|manager|[\w-]{1,32} to join)"
_HIRING = rf"(?:hiring|(?:seeking|looking for) {_CANDIDATE})"
# Each adjective consumes its separator. Bound both sides of the business noun
# and stay inside this sentence, even in a flattened posting.
_PARTNERSHIP = re.compile(
    r"\b(?:partnering|partnered|working) with (?:an?|the) (?:[\w-]{1,32},? ){0,10}"
    r"(?:company|firm|startup|organization|business|enterprise)\b"
    r"[^.!?;]{0,160}?\bto hire (?:an? |the |their )?[\w-]+", re.I,
)
_CLIENT = re.compile(
    r"\b(?:our client is(?! not\b)|"
    rf"our client{_ASIDE} (?:seeks|needs|is (?:seeking|hiring|looking for))|"
    rf"my client{_ASIDE} (?:is {_HIRING}|(?:seeks|needs) {_CANDIDATE})|"
    r"(?:on behalf of|(?:hiring|recruiting) for) (?:our|a) client|"
    r"partnering with our client to (?:hire|recruit)|"
    rf"(?:hiring|recruiting) for (?:[\w-]{{1,32}} ){{1,8}}on behalf of {_EMPLOYER}|"
    rf"we(?:['’]re| are) (?:partner(?:ed|ing) with {_EMPLOYER}(?=$|[.!?]| that| building| to (?:find|hire|recruit) )|"
    rf"working with {_EMPLOYER},? (?:to hire|{_HIRING})))\b", re.I,
)


def _recruiter_sentence(company, text):
    name = " ".join(company.split()).casefold()
    description = ""
    for paragraph in text.splitlines():
        for sentence in _SENTENCE.split(paragraph):
            line = " ".join(_clean(sentence).split())
            if _CLIENT.search(line) or _PARTNERSHIP.search(line):
                return line
            subject, _, about = line.casefold().partition(" is ")
            if not description and subject == name and _AGENCY_DESCRIPTION.match(about):
                description = line
    return description


def recruiter_evidence(company, text):
    """Return a verified quote, an empty string for a name alone, or None."""
    sentence = _recruiter_sentence(company, text)
    if sentence and (quote := posting_quote(sentence, " ".join(text.split()))):
        return quote
    return "" if _AGENCY.search(company.strip()) else None
